# Vortex Auto Downloader
# Simple Mode (default): auto-loads two defaults; manual loads hidden.
# Advanced Mode: manual loads + matching options + per-template rules.
# Auto-pause on user input; resume after idle seconds (default 5.0).
# Title-filtered Ctrl+W close.
# Synthetic-activity guard prevents the idle pause from reacting to the bot's own input.

import time, random, threading, os, sys
from pathlib import Path
import tkinter as tk
from tkinter import scrolledtext, messagebox
import pyautogui as pag
from PIL import ImageGrab, Image
import numpy as np
import cv2

# global input listeners for pause-on-input (read-only)
try:
    from pynput import keyboard as pyn_kb, mouse as pyn_mouse
except Exception:
    pyn_kb, pyn_mouse = None, None

# ---- paths (anchored to script folder) ----
SCRIPT_DIR = Path(__file__).resolve().parent
ASSET_DIR = SCRIPT_DIR / "clicker_assets"
ASSET_DIR.mkdir(exist_ok=True)

# ---- config ----
DEFAULT_SCALES = [0.9, 0.95, 1.0, 1.05, 1.1]
DEFAULT_THRESHOLD = 0.86
SLEEP_FOUND = (0.25, 0.55)
SLEEP_NOT_FOUND = (0.40, 0.70)
DEFAULT_CLOSE_DELAY = 1.00
IDLE_DEFAULT_SECONDS = 5.0  # requested default

# Simple Mode built-ins (filenames without ext; supports .png/.jpg/.jpeg)
SIMPLE_DEFAULTS = [
    ("simple_default_1", None),   # first: click only
    ("simple_default_2", 1.00),   # second: click + auto-close after 1s
]
ACCEPT_EXTS = (".png", ".jpg", ".jpeg")

# pyautogui failsafe: fling mouse to top-left to abort
pag.FAILSAFE = True

try:
    import win32gui
except Exception:
    win32gui = None

# ---- helpers ----
def pil_to_cv(img):
    return cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)

def match_multi_scale(hay_cv, needle_cv, scales, thr):
    gray_h = cv2.cvtColor(hay_cv, cv2.COLOR_BGR2GRAY)
    gray_n0 = cv2.cvtColor(needle_cv, cv2.COLOR_BGR2GRAY)
    best = None
    for s in scales:
        templ = cv2.resize(
            gray_n0,
            (max(1, int(gray_n0.shape[1]*s)), max(1, int(gray_n0.shape[0]*s))),
            interpolation=cv2.INTER_AREA
        ) if s != 1.0 else gray_n0
        if templ.shape[0] > gray_h.shape[0] or templ.shape[1] > gray_h.shape[1]:
            continue
        res = cv2.matchTemplate(gray_h, templ, cv2.TM_CCOEFF_NORMED)
        _, maxv, _, maxpt = cv2.minMaxLoc(res)
        if best is None or maxv > best[0]:
            best = (maxv, maxpt, templ.shape[::-1])
    if best and best[0] >= thr:
        score, (x, y), (w, h) = best
        return score, (x + w // 2, y + h // 2)
    return None

def get_foreground_title():
    if not win32gui:
        return ""
    try:
        hwnd = win32gui.GetForegroundWindow()
        return win32gui.GetWindowText(hwnd) or ""
    except Exception:
        return ""

def find_asset_variants(basename: str):
    for ext in ACCEPT_EXTS:
        p = ASSET_DIR / f"{basename}{ext}"
        if p.exists():
            return p
    return None

# ---- app ----
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Vortex Auto Downloader")
        self.geometry("820x600")

        # state
        self.templates = []  # list of dicts: {"cv","label","per_close_delay"}
        self.running = False
        self.activity_ts = 0.0
        self._pause_logged = False
        self._synth_guard_until = 0.0  # ignore input events during bot actions

        # top row: mode
        top = tk.Frame(self); top.pack(fill="x", padx=10, pady=(10,6))
        self.simple_mode = tk.BooleanVar(value=True)
        tk.Checkbutton(
            top,
            text="Simple Mode (auto-load defaults; manual loading hidden)",
            variable=self.simple_mode,
            command=self._switch_mode
        ).pack(side="left")

        # body container (rebuilt per mode)
        self.body = tk.Frame(self); self.body.pack(fill="both", expand=True)

        # log pinned at bottom always
        self.log_label = tk.Label(self, text="Log:")
        self.log = scrolledtext.ScrolledText(self, state="disabled", height=14)
        self.log_label.pack(anchor="w", padx=10)
        self.log.pack(fill="both", expand=True, padx=10, pady=(0,10))

        # listeners
        self._kb_listener = None
        self._mouse_listener = None
        self._start_input_listeners()

        # initial UI + load defaults
        self._build_simple_ui()
        self._load_simple_defaults()

    # ---------- layout builders ----------
    def _clear_body(self):
        for w in self.body.winfo_children():
            w.destroy()

    def _build_shared_controls(self, parent):
        run = tk.LabelFrame(parent, text="Run"); run.pack(fill="x", padx=10, pady=(0,8))
        self.minimize_on_start = getattr(self, "minimize_on_start", tk.BooleanVar(value=False))
        tk.Checkbutton(run, text="Minimize this window while running", variable=self.minimize_on_start)\
            .pack(anchor="w", padx=8, pady=(6,4))

        pause = tk.Frame(run); pause.pack(anchor="w", padx=8, pady=(0,6))
        self.pause_on_input = getattr(self, "pause_on_input", tk.BooleanVar(value=True))
        tk.Checkbutton(pause, text="Pause while I'm using mouse/keyboard", variable=self.pause_on_input)\
            .pack(side="left")
        tk.Label(pause, text="Resume after idle (s)").pack(side="left", padx=(12,0))
        self.idle_resume_secs = getattr(self, "idle_resume_secs", tk.DoubleVar(value=IDLE_DEFAULT_SECONDS))
        tk.Entry(pause, textvariable=self.idle_resume_secs, width=6).pack(side="left", padx=6)

        btns = tk.Frame(run); btns.pack(anchor="w", padx=8, pady=(0,8))
        tk.Button(btns, text="Start Loop", width=12, command=self.start).pack(side="left")
        tk.Button(btns, text="Stop", width=10, command=self.stop).pack(side="left", padx=8)

    def _build_simple_ui(self):
        self._clear_body()
        self._build_shared_controls(self.body)

        # Summary strip only (no advanced widgets)
        info = tk.Frame(self.body); info.pack(fill="x", padx=10, pady=(0,4))
        self.info = tk.Label(info, text="0 template(s) loaded")
        self.info.pack(side="left")

    def _build_advanced_ui(self):
        self._clear_body()
        self._build_shared_controls(self.body)

        # Load + info
        filebox = tk.LabelFrame(self.body, text="Templates"); filebox.pack(fill="x", padx=10, pady=(0,8))
        top = tk.Frame(filebox); top.pack(fill="x", padx=8, pady=(6,4))
        self.load_btn = tk.Button(top, text="Load Template from Clipboard", command=self._load_clipboard)
        self.load_btn.pack(side="left")
        self.info = tk.Label(top, text=f"{len(self.templates)} template(s) loaded")
        self.info.pack(side="left", padx=10)

        # matching options
        opt = tk.LabelFrame(self.body, text="Matching"); opt.pack(fill="x", padx=10, pady=(0,8))
        row = tk.Frame(opt); row.pack(fill="x", padx=8, pady=6)
        tk.Label(row, text="Threshold").pack(side="left")
        self.thr_var = getattr(self, "thr_var", tk.DoubleVar(value=DEFAULT_THRESHOLD))
        tk.Entry(row, textvariable=self.thr_var, width=6).pack(side="left", padx=6)
        tk.Label(row, text="Scales (comma)").pack(side="left", padx=(12,0))
        self.scales_var = getattr(self, "scales_var", tk.StringVar(value=",".join(map(str, DEFAULT_SCALES))))
        tk.Entry(row, textvariable=self.scales_var, width=22).pack(side="left", padx=6)

        # title filter
        filt = tk.LabelFrame(self.body, text="Close Filter"); filt.pack(fill="x", padx=10, pady=(0,8))
        rowf = tk.Frame(filt); rowf.pack(fill="x", padx=8, pady=6)
        self.use_title_filter = getattr(self, "use_title_filter", tk.BooleanVar(value=True if win32gui else False))
        tk.Checkbutton(
            rowf, text="Only close if foreground title contains:",
            variable=self.use_title_filter,
            state=("normal" if win32gui else "disabled")
        ).pack(side="left")
        self.close_filter = getattr(self, "close_filter", tk.StringVar(value="Nexus Mods|Brave|Chrome|Firefox"))
        tk.Entry(rowf, textvariable=self.close_filter, width=40).pack(side="left", padx=6)

        # per-template rules
        grp = tk.LabelFrame(self.body, text="Per-template Close Rule"); grp.pack(fill="x", padx=10, pady=(0,8))
        inner = tk.Frame(grp); inner.pack(fill="x", padx=8, pady=8)
        left = tk.Frame(inner); left.pack(side="left", fill="y")
        right = tk.Frame(inner); right.pack(side="left", fill="x", expand=True, padx=12)

        tk.Label(left, text="Templates").pack(anchor="w")
        self.tpl_list = tk.Listbox(left, width=36, height=8, exportselection=False)
        self.tpl_list.pack()
        self.tpl_list.bind("<<ListboxSelect>>", self._on_template_select)

        self.tpl_close_enable = getattr(self, "tpl_close_enable", tk.BooleanVar(value=False))
        tk.Checkbutton(right, text="Close after this template", variable=self.tpl_close_enable).pack(anchor="w")
        r2 = tk.Frame(right); r2.pack(anchor="w", pady=(4,0))
        tk.Label(r2, text="Delay (s)").pack(side="left")
        self.tpl_delay_var = getattr(self, "tpl_delay_var", tk.DoubleVar(value=DEFAULT_CLOSE_DELAY))
        tk.Entry(r2, textvariable=self.tpl_delay_var, width=6).pack(side="left", padx=6)
        tk.Button(right, text="Apply to Selected", command=self._apply_per_template_rule)\
            .pack(anchor="w", pady=(6,0))

        # populate list
        self._refresh_template_list()

    # ---------- mode switches ----------
    def _switch_mode(self):
        if self.simple_mode.get():
            # leaving Advanced → Simple: drop all templates and load defaults
            self.templates.clear()
            self._build_simple_ui()
            self._load_simple_defaults()
        else:
            # leaving Simple → Advanced: drop simple defaults; start fresh for manual loads
            self.templates.clear()
            self._build_advanced_ui()
            self.info.config(text="0 template(s) loaded")

    # ---------- logging ----------
    def _log(self, s):
        self.log.config(state="normal")
        self.log.insert("end", s)
        self.log.see("end")
        self.log.config(state="disabled")

    # ---------- load defaults / clipboard ----------
    def _load_simple_defaults(self):
        loaded = 0
        for base, close_delay in SIMPLE_DEFAULTS:
            p = find_asset_variants(base)
            if not p:
                self._log(f"[i] Missing: {base}.(png/jpg/jpeg) in {ASSET_DIR}\n")
                continue
            try:
                img = Image.open(p).convert("RGB")
                cv = pil_to_cv(img)
                t = {"cv": cv,
                     "label": f"Template #{len(self.templates)+1} (Simple: {p.stem})",
                     "per_close_delay": close_delay}
                self.templates.append(t)
                loaded += 1
                self._log(f"[+] Loaded {p.name}: " + ("click only\n" if close_delay is None
                                                      else f"auto-close after {close_delay:.2f}s\n"))
            except Exception as e:
                self._log(f"[!] Failed to load {p}: {e}\n")

        self.info.config(text=f"{len(self.templates)} template(s) loaded")
        if loaded == 0:
            messagebox.showwarning(
                "Templates missing",
                "Simple Mode couldn’t find default templates.\n\n"
                "Place these in:\n"
                f"{ASSET_DIR}\n\n"
                "  simple_default_1.(png/jpg/jpeg)\n"
                "  simple_default_2.(png/jpg/jpeg)"
            )

    def _load_clipboard(self):
        if self.simple_mode.get():
            return  # hidden/unused in Simple
        clip = ImageGrab.grabclipboard()
        if clip is None:
            self._log("[!] Clipboard has no image (Win+Shift+S first)\n"); return
        if isinstance(clip, list):
            clip = Image.open(clip[0])
        cv = pil_to_cv(clip.convert("RGB"))
        label = f"Template #{len(self.templates)+1}"
        self.templates.append({"cv": cv, "label": label, "per_close_delay": None})
        self._refresh_template_list()
        self._log(f"[+] Loaded {label} from clipboard (click only)\n")

    def _refresh_template_list(self):
        if not hasattr(self, "tpl_list"):
            self.info.config(text=f"{len(self.templates)} template(s) loaded")
            return
        self.tpl_list.delete(0, "end")
        for t in self.templates:
            self.tpl_list.insert("end", t["label"])
        self.info.config(text=f"{len(self.templates)} template(s) loaded")

    # ---------- per-template rule UI (advanced) ----------
    def _on_template_select(self, _evt=None):
        if self.simple_mode.get():
            return
        idx = self._get_selected_index()
        if idx is None: return
        t = self.templates[idx]
        if t["per_close_delay"] is None:
            self.tpl_close_enable.set(False)
        else:
            self.tpl_close_enable.set(True)
            self.tpl_delay_var.set(float(t["per_close_delay"]))

    def _apply_per_template_rule(self):
        idx = self._get_selected_index()
        if idx is None:
            messagebox.showinfo("No selection", "Select a template in the list.")
            return
        if self.tpl_close_enable.get():
            try:
                d = float(self.tpl_delay_var.get())
            except Exception:
                d = DEFAULT_CLOSE_DELAY
            self.templates[idx]["per_close_delay"] = max(0.0, d)
            self._log(f"[=] {self.templates[idx]['label']}: close set (delay={d:.2f}s)\n")
        else:
            self.templates[idx]["per_close_delay"] = None
            self._log(f"[=] {self.templates[idx]['label']}: close cleared\n")

    def _get_selected_index(self):
        if not hasattr(self, "tpl_list"): return None
        sel = self.tpl_list.curselection()
        if not sel: return None
        return int(sel[0])

    # ---------- control ----------
    def start(self):
        if self.running: return
        if not self.templates:
            messagebox.showerror("No templates", "No templates loaded.")
            return
        self.running = True
        if getattr(self, "minimize_on_start", tk.BooleanVar(value=False)).get():
            self.iconify()
        self._log("[*] Starting loop…\n")
        threading.Thread(target=self._worker, daemon=True).start()

    def stop(self):
        self.running = False
        self._log("[x] Stop requested\n")

    # ---------- close action ----------
    def _close_thread(self, delay):
        try:
            time.sleep(max(0.0, delay))
            # extend guard to cover the Ctrl+W hotkey we will send
            self._synth_guard_until = max(self._synth_guard_until, time.time() + 0.3)
            if getattr(self, "use_title_filter", tk.BooleanVar(value=False)).get() and win32gui:
                title_now = get_foreground_title()
                tokens = [t.strip().lower() for t in (getattr(self, "close_filter", tk.StringVar(value="")).get() or "").split("|") if t.strip()]
                if tokens and not any(t in title_now.lower() for t in tokens):
                    self._log(f"[×] Close skipped (title '{title_now}' didn't match filter)\n")
                    return
            pag.hotkey("ctrl", "w")
            self._log("[×] Close (Ctrl+W) sent\n")
        except Exception as e:
            self._log(f"[!] Close thread error: {e}\n")

    def _schedule_close(self, delay):
        threading.Thread(target=self._close_thread, args=(delay,), daemon=True).start()

    # ---------- listeners (pause-on-input) ----------
    def _start_input_listeners(self):
        if not (pyn_kb and pyn_mouse):
            self._log("[!] pynput not available; pause-on-input disabled.\n")
            return

        def bump_activity(*_):
            # Ignore events that occur during our synthetic actions
            if time.time() < getattr(self, "_synth_guard_until", 0.0):
                return
            self.activity_ts = time.time()

        try:
            self._kb_listener = pyn_kb.Listener(on_press=lambda *_: bump_activity())
            self._kb_listener.start()
            self._mouse_listener = pyn_mouse.Listener(
                on_move=lambda *_: bump_activity(),
                on_click=lambda *_: bump_activity(),
                on_scroll=lambda *_: bump_activity()
            )
            self._mouse_listener.start()
            self._log("[=] Input listeners active.\n")
        except Exception as e:
            self._log(f"[!] Failed to start input listeners: {e}\n")

    # ---------- worker ----------
    def _worker(self):
        # In Simple Mode we still use defaults if advanced vars aren't present
        try:
            thr = float(self.thr_var.get())
        except Exception:
            thr = DEFAULT_THRESHOLD
        try:
            scales = [float(x.strip()) for x in self.scales_var.get().split(",") if x.strip()]
        except Exception:
            scales = DEFAULT_SCALES

        while self.running:
            # pause-on-input
            if getattr(self, "pause_on_input", tk.BooleanVar(value=True)).get():
                idle_for = time.time() - self.activity_ts
                try:
                    idle_needed = max(0.0, float(self.idle_resume_secs.get() or 0.0))
                except Exception:
                    idle_needed = IDLE_DEFAULT_SECONDS
                if idle_for < idle_needed:
                    if not self._pause_logged:
                        self._log("[…] Paused: user activity detected\n")
                        self._pause_logged = True
                    time.sleep(0.08)
                    continue
                elif self._pause_logged:
                    self._log("[→] Resumed (idle)\n")
                    self._pause_logged = False

            try:
                screen = pag.screenshot()
                hay = pil_to_cv(screen)
                clicked_any = False

                for tmpl in self.templates:
                    m = match_multi_scale(hay, tmpl["cv"], scales, thr)
                    if m:
                        score, (cx, cy) = m

                        # set guard so our own click doesn't look like user activity
                        self._synth_guard_until = time.time() + 0.8

                        pag.moveTo(cx, cy, duration=random.uniform(0.05, 0.12))
                        pag.mouseDown(); time.sleep(0.06); pag.mouseUp()
                        self._log(f"[+] {tmpl['label']} clicked at {cx},{cy} score={score:.2f}\n")
                        clicked_any = True

                        if tmpl["per_close_delay"] is not None:
                            # keep guard active slightly longer (close thread also extends)
                            self._synth_guard_until = max(self._synth_guard_until, time.time() + 0.2)
                            self._schedule_close(tmpl["per_close_delay"])

                        time.sleep(random.uniform(*SLEEP_FOUND))
                if not clicked_any:
                    time.sleep(random.uniform(*SLEEP_NOT_FOUND))
            except Exception as e:
                self._log(f"[!] Worker error: {e}\n")
                time.sleep(0.2)

        self._log("[=] Idle.\n")

    def on_close(self):
        self.running = False
        try:
            if self._kb_listener: self._kb_listener.stop()
        except Exception: pass
        try:
            if self._mouse_listener: self._mouse_listener.stop()
        except Exception: pass
        self.after(150, self.destroy)

if __name__ == "__main__":
    App().mainloop()
