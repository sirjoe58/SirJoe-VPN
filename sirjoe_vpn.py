"""SirJoe VPN - pannello di controllo per Cloudflare WARP (Windows).

Richiede il client ufficiale "Cloudflare WARP" installato (fornisce warp-cli.exe).
Funzioni: Connetti/Disconnetti, stato, IP pubblico, avvio con Windows, icona vicino
all'orologio e AVVIO AUTOMATICO della VPN quando parte un programma della lista.

Nota: WARP non ha il vero split tunnelling per programma. Finche' un programma
della lista e' aperto, tutto il traffico del PC passa dalla VPN.
"""
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.request
from tkinter import filedialog, messagebox

try:
    import winreg
except ImportError:  # non-Windows (solo per test)
    winreg = None

try:
    import pystray
    from PIL import Image, ImageDraw
except ImportError:
    pystray = None

APP = "SirJoe VPN"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
NO_WINDOW = 0x08000000 if os.name == "nt" else 0
WARP_PATHS = [
    r"C:\Program Files\Cloudflare\Cloudflare WARP\warp-cli.exe",
    r"C:\Program Files (x86)\Cloudflare\Cloudflare WARP\warp-cli.exe",
]
GREEN, RED, GREY, ORANGE = "#1e9e4a", "#c62828", "#757575", "#ef8f00"

CFG_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "SirJoeVPN")
CFG_FILE = os.path.join(CFG_DIR, "config.json")
DEFAULT_CFG = {"programs": [], "auto": True, "auto_off": True}
WATCH_EVERY = 3      # secondi tra un controllo dei programmi e l'altro
OFF_DELAY = 10       # secondi dopo la chiusura dell'ultimo programma prima di spegnere
COOLDOWN = 8         # secondi di pausa dopo ogni connessione/disconnessione


# ---------- configurazione ----------
def load_cfg():
    cfg = dict(DEFAULT_CFG)
    try:
        with open(CFG_FILE, encoding="utf-8") as f:
            data = json.load(f)
        cfg.update({k: data[k] for k in DEFAULT_CFG if k in data})
    except Exception:  # noqa: BLE001
        pass
    cfg["programs"] = [str(p).lower() for p in cfg["programs"]]
    return cfg


def save_cfg(cfg):
    try:
        os.makedirs(CFG_DIR, exist_ok=True)
        with open(CFG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except Exception:  # noqa: BLE001
        pass


# ---------- WARP ----------
def find_warp():
    exe = shutil.which("warp-cli")
    if exe:
        return exe
    for p in WARP_PATHS:
        if os.path.exists(p):
            return p
    return None


def warp(*args):
    """Esegue warp-cli e ritorna l'output; None se WARP non e' installato."""
    exe = find_warp()
    if not exe:
        return None
    try:
        r = subprocess.run(
            [exe, *args], capture_output=True, text=True, timeout=25,
            errors="replace", creationflags=NO_WINDOW,
        )
        return (r.stdout + r.stderr).strip()
    except Exception as e:  # noqa: BLE001
        return str(e)


def get_state():
    out = warp("status")
    if out is None:
        return "missing"
    lo = out.lower()
    if "disconnected" in lo:
        return "off"
    if "connecting" in lo:
        return "connecting"
    if "connected" in lo:
        return "on"
    return "unknown"


def public_info():
    """(ip, warp_attivo) dal servizio di Cloudflare; (None, False) se offline."""
    try:
        with urllib.request.urlopen("https://www.cloudflare.com/cdn-cgi/trace", timeout=6) as r:
            lines = r.read().decode().splitlines()
        d = dict(line.split("=", 1) for line in lines if "=" in line)
        return d.get("ip", "?"), d.get("warp", "off") == "on"
    except Exception:  # noqa: BLE001
        return None, False


def do_connect():
    out = warp("connect") or ""
    lo = out.lower()
    if "registration" in lo and ("missing" in lo or "no " in lo):
        reg = warp("registration", "new") or ""
        if "unknown" in reg.lower() or "unrecognized" in reg.lower() or "error" in reg.lower():
            warp("register")  # versioni piu' vecchie del client
        warp("connect")


# ---------- programmi in esecuzione ----------
def parse_tasklist(text):
    names = set()
    for line in text.splitlines():
        if line.startswith('"'):
            names.add(line.split('","')[0].strip('"').lower())
    return names


def running_names():
    try:
        r = subprocess.run(
            ["tasklist", "/fo", "csv", "/nh"], capture_output=True, text=True,
            timeout=15, errors="replace", creationflags=NO_WINDOW,
        )
        return parse_tasklist(r.stdout)
    except Exception:  # noqa: BLE001
        return set()


# ---------- avvio con Windows ----------
def autostart_get():
    if not winreg:
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, APP)
        return True
    except OSError:
        return False


def autostart_set(on):
    if not winreg:
        return
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            exe = sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__)
            winreg.SetValueEx(k, APP, 0, winreg.REG_SZ, f'"{exe}" --minimized')
        else:
            try:
                winreg.DeleteValue(k, APP)
            except OSError:
                pass


def tray_image(color):
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    ImageDraw.Draw(img).ellipse((6, 6, 58, 58), fill=color)
    return img


class App:
    def __init__(self, start_hidden=False):
        self.cfg = load_cfg()
        self.root = tk.Tk()
        self.root.title(APP)
        self.root.geometry("380x640")
        self.root.resizable(False, False)
        self.q = queue.Queue()
        self.busy = False
        self.state = "unknown"
        self.icon = None
        # logica avvio automatico
        self.matched_now = False
        self.auto_started = False   # la VPN l'ho accesa io (automatico)
        self.suppress = False       # l'utente l'ha spenta a mano mentre il programma era aperto
        self.no_match_since = None
        self.last_action = 0.0

        tk.Label(self.root, text=APP, font=("Segoe UI", 16, "bold")).pack(pady=(14, 2))
        self.lbl_state = tk.Label(self.root, text="...", font=("Segoe UI", 13))
        self.lbl_state.pack(pady=4)
        self.btn = tk.Button(
            self.root, text="Connetti", font=("Segoe UI", 15, "bold"),
            width=14, height=2, fg="white", bg=GREY, command=self.toggle,
        )
        self.btn.pack(pady=10)
        self.lbl_ip = tk.Label(self.root, text="IP pubblico: ...", font=("Segoe UI", 10))
        self.lbl_ip.pack()
        self.lbl_warp = tk.Label(self.root, text="", font=("Segoe UI", 10))
        self.lbl_warp.pack()

        # --- sezione programmi ---
        box = tk.LabelFrame(self.root, text=" Avvio automatico con i programmi ", padx=8, pady=6)
        box.pack(fill="x", padx=14, pady=(14, 4))
        self.var_auto = tk.BooleanVar(value=self.cfg["auto"])
        tk.Checkbutton(
            box, text="Accendi la VPN quando parte un programma della lista",
            variable=self.var_auto, command=self.on_opts, anchor="w", justify="left",
            wraplength=320,
        ).pack(fill="x")
        self.var_off = tk.BooleanVar(value=self.cfg["auto_off"])
        tk.Checkbutton(
            box, text="Spegnila quando li chiudo tutti",
            variable=self.var_off, command=self.on_opts, anchor="w",
        ).pack(fill="x")
        self.lst = tk.Listbox(box, height=6, font=("Segoe UI", 10), activestyle="none")
        self.lst.pack(fill="x", pady=(6, 4))
        row = tk.Frame(box)
        row.pack(fill="x")
        tk.Button(row, text="Aggiungi...", command=self.add_program).pack(side="left")
        tk.Button(row, text="Rimuovi", command=self.remove_program).pack(side="left", padx=6)
        self.fill_list()

        self.var_start = tk.BooleanVar(value=autostart_get())
        tk.Checkbutton(
            self.root, text="Avvia con Windows (in background)",
            variable=self.var_start, command=lambda: autostart_set(self.var_start.get()),
        ).pack(pady=(8, 0))
        tk.Label(
            self.root, fg=GREY, font=("Segoe UI", 8), justify="center",
            text="Cifra il traffico con Cloudflare WARP. L'IP resta del tuo paese.\n"
                 "Con un programma della lista aperto, tutto il PC passa dalla VPN.",
        ).pack(pady=6)

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        if pystray:
            self.start_tray()
        if start_hidden and pystray:
            self.root.withdraw()

        threading.Thread(target=self._watch_loop, daemon=True).start()
        self.refresh()
        self.root.after(200, self.poll_queue)
        self.root.after(4000, self.auto_refresh)

    # --- lista programmi ---
    def fill_list(self):
        self.lst.delete(0, "end")
        for p in self.cfg["programs"]:
            self.lst.insert("end", p)

    def add_program(self):
        path = filedialog.askopenfilename(
            title="Scegli il programma", filetypes=[("Programmi", "*.exe"), ("Tutti", "*.*")]
        )
        if not path:
            return
        name = os.path.basename(path).lower()
        if name and name not in self.cfg["programs"]:
            self.cfg["programs"].append(name)
            save_cfg(self.cfg)
            self.fill_list()

    def remove_program(self):
        sel = self.lst.curselection()
        if not sel:
            return
        del self.cfg["programs"][sel[0]]
        save_cfg(self.cfg)
        self.fill_list()

    def on_opts(self):
        self.cfg["auto"] = self.var_auto.get()
        self.cfg["auto_off"] = self.var_off.get()
        save_cfg(self.cfg)

    # --- controllo programmi (thread) ---
    def _watch_loop(self):
        while True:
            progs = list(self.cfg["programs"])
            if progs and self.cfg["auto"]:
                names = running_names()
                self.q.put(("match", any(p in names for p in progs)))
            else:
                self.q.put(("match", False))
            time.sleep(WATCH_EVERY)

    def on_match(self, matched):
        self.matched_now = matched
        if matched:
            self.no_match_since = None
        else:
            self.suppress = False
        if not self.cfg["auto"] or self.busy or self.state in ("missing", "connecting", "unknown"):
            return
        if time.time() - self.last_action < COOLDOWN:
            return
        if matched:
            if self.state == "off" and not self.suppress:
                self.start_action(want_off=False, auto=True)
        else:
            if self.state == "off":
                self.auto_started = False
            elif self.state == "on" and self.auto_started and self.cfg["auto_off"]:
                if self.no_match_since is None:
                    self.no_match_since = time.time()
                elif time.time() - self.no_match_since >= OFF_DELAY:
                    self.start_action(want_off=True, auto=True)

    # --- stato ---
    def refresh(self):
        threading.Thread(target=self._refresh_worker, daemon=True).start()

    def _refresh_worker(self):
        st = get_state()
        ip, on = public_info() if st != "missing" else (None, False)
        self.q.put(("state", st, ip, on))

    def auto_refresh(self):
        if not self.busy:
            self.refresh()
        self.root.after(4000, self.auto_refresh)

    def poll_queue(self):
        try:
            while True:
                msg = self.q.get_nowait()
                if msg[0] == "state":
                    self.apply_state(*msg[1:])
                elif msg[0] == "match":
                    self.on_match(msg[1])
                elif msg[0] == "done":
                    self.busy = False
                    self.last_action = time.time()
                    self.refresh()
        except queue.Empty:
            pass
        self.root.after(200, self.poll_queue)

    def apply_state(self, st, ip, warp_on):
        self.state = st
        if st == "missing":
            self.lbl_state.config(text="WARP non installato", fg=RED)
            self.btn.config(text="Scarica WARP", bg=ORANGE, state="normal")
        elif st == "on":
            self.lbl_state.config(text="Protetto", fg=GREEN)
            self.btn.config(text="Disconnetti", bg=GREEN, state="normal")
        elif st == "connecting":
            self.lbl_state.config(text="Connessione...", fg=ORANGE)
            self.btn.config(text="Attendi", bg=ORANGE, state="disabled")
        else:
            self.lbl_state.config(text="Non protetto", fg=RED)
            self.btn.config(text="Connetti", bg=RED, state="normal")
        self.lbl_ip.config(text=f"IP pubblico: {ip or 'non disponibile'}")
        if st == "on" and ip:
            self.lbl_warp.config(text="Verifica Cloudflare: " + ("OK" if warp_on else "NON confermata"))
        else:
            self.lbl_warp.config(text="")
        if self.icon:
            self.icon.icon = tray_image(GREEN if st == "on" else RED)
            self.icon.title = f"{APP} - " + ("protetto" if st == "on" else "non protetto")

    # --- azioni ---
    def toggle(self):
        if self.busy:
            return
        if self.state == "missing":
            import webbrowser
            webbrowser.open("https://one.one.one.one/")
            messagebox.showinfo(APP, "Installa Cloudflare WARP, poi riapri questa app.")
            return
        self.start_action(want_off=(self.state == "on"), auto=False)

    def start_action(self, want_off, auto):
        self.busy = True
        self.last_action = time.time()
        self.auto_started = auto and not want_off
        if want_off and not auto and self.matched_now:
            self.suppress = True  # spenta a mano: non riaccenderla finche' il programma resta aperto
        self.btn.config(state="disabled", text="Attendi")
        threading.Thread(target=self._action_worker, args=(want_off,), daemon=True).start()

    def _action_worker(self, want_off):
        if want_off:
            warp("disconnect")
        else:
            do_connect()
        self.q.put(("done",))

    # --- tray ---
    def start_tray(self):
        menu = pystray.Menu(
            pystray.MenuItem("Apri", lambda: self.root.after(0, self.show), default=True),
            pystray.MenuItem("Connetti / Disconnetti", lambda: self.root.after(0, self.toggle)),
            pystray.MenuItem("Esci", lambda: self.root.after(0, self.quit)),
        )
        self.icon = pystray.Icon(APP, tray_image(RED), APP, menu)
        threading.Thread(target=self.icon.run, daemon=True).start()

    def show(self):
        self.root.deiconify()
        self.root.lift()

    def on_close(self):
        if pystray:
            self.root.withdraw()  # resta nell'area di notifica
        else:
            self.quit()

    def quit(self):
        if self.icon:
            self.icon.stop()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    App(start_hidden="--minimized" in sys.argv).run()
