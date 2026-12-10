"""Shared by the agent and the admin app: config paths and a self-reconnecting WebSocket link."""
import glob
import hashlib
import json
import os
import ssl
import sys
import threading
import subprocess
import time
import urllib.request

import websocket  # websocket-client


def app_dir():
    return os.path.dirname(sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__))


def data_dir():
    d = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "RemoteSup")
    os.makedirs(d, exist_ok=True)
    return d


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1)


def pinned_cert():
    """Server certificate the apps trust: "cert" inside config.json (as the panel downloads it) or a server.cer file."""
    cert = load_json(os.path.join(app_dir(), "config.json"), {}).get("cert")
    if cert:
        return cert.encode()
    try:
        with open(os.path.join(app_dir(), "server.cer"), "rb") as f:
            return f.read()
    except OSError:
        return None


def ssl_context():
    """Trust only the pinned certificate when there is one (self-signed on a bare IP), else the normal CA store."""
    data = pinned_cert()
    if not data:
        return ssl.create_default_context()
    ctx = ssl.create_default_context(cadata=data.decode() if data.lstrip().startswith(b"-----") else data)
    ctx.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)  # pinned self-signed cert; strict CA checks add nothing
    return ctx


_own_sha = None


def update_exe(server, app, sha, whoami):
    """Swap the running exe for the server's build `sha`. Returns True once the new exe is in place (restart to use it).
    The download is checked against the sha and must answer `--whoami` with the right code, so a wrong or broken
    upload is never installed."""
    global _own_sha
    exe = sys.executable
    if not getattr(sys, "frozen", False) or not sha:
        return False
    for old in glob.glob(exe + "*.old"):  # leftovers of earlier updates, free once that process is gone
        try:
            os.remove(old)
        except OSError:
            pass
    if _own_sha is None:
        with open(exe, "rb") as f:
            _own_sha = hashlib.sha256(f.read()).hexdigest()
    if _own_sha == sha:
        return False
    data = urllib.request.urlopen(f"{server.rstrip('/')}/updates/{app}", context=ssl_context(), timeout=300).read()
    if hashlib.sha256(data).hexdigest() != sha:
        raise ValueError("download não confere com a versão publicada")
    new = exe + ".new.exe"
    with open(new, "wb") as f:
        f.write(data)
    os.chmod(new, 0o755)
    try:
        ok = subprocess.run([new, "--whoami"], timeout=120, creationflags=0x08000000 if os.name == "nt" else 0).returncode == whoami
    except (OSError, subprocess.SubprocessError):  # not runnable at all
        ok = False
    if not ok:
        os.remove(new)
        _own_sha = sha  # don't retry this build; wait for the next publish
        raise ValueError(f"o arquivo publicado não é o app '{app}'")
    os.replace(exe, f"{exe}.{int(time.time())}.old")  # Windows lets a running exe be renamed, not overwritten
    os.replace(new, exe)
    _own_sha = sha
    return True


def ws_url(server):
    return server.rstrip("/").replace("https://", "wss://").replace("http://", "ws://") + "/ws"


class Link:
    """Keeps one WebSocket to the server open (reconnecting every 3s). on_message runs on the link thread."""

    def __init__(self, server, hello, on_message):
        self.url, self.hello, self.on_message = ws_url(server), hello, on_message
        self.ws = None
        self.lock = threading.Lock()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while True:
            try:
                ws = websocket.create_connection(self.url, timeout=10, sslopt={"context": ssl_context()})
                ws.settimeout(90)  # server pings every 30s, so 90s of silence means the link is dead -> reconnect
                ws.send(json.dumps(self.hello()))
                self.ws = ws
                self.on_message({"type": "_connected"})
                while True:
                    self.on_message(json.loads(ws.recv()))
            except Exception as e:  # any failure -> drop socket and retry
                self.ws = None
                self.on_message({"type": "_disconnected", "error": str(e)})
                time.sleep(3)

    def send(self, msg):
        ws = self.ws
        if not ws:
            return False
        try:
            with self.lock:  # frames and UI messages are sent from different threads
                ws.send(json.dumps(msg))
            return True
        except Exception:
            return False


# ---------------- UpDown visual identity ----------------
NAVY, DEEP, BLUE, CYAN, LILAC, BG = "#1b0688", "#01017a", "#2100cf", "#00bff2", "#c16ffd", "#f4f3fa"
TXT, MUTED, LINE, CARD, SOFT = "#14103a", "#6e6893", "#e2def0", "#ffffff", "#f7f6fc"
OK, BAD, WARN = "#12a150", "#dc2626", "#c26a05"
FONT = "Segoe UI"


def asset(name):
    # PyInstaller --onefile unpacks --add-data files under sys._MEIPASS
    return os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))), "assets", name)


def brand(root, subtitle):
    """Icon, ttk styles and the 'updown' header bar for a Tk root window. Returns the bar (pack extra widgets right)."""
    import tkinter as tk
    from tkinter import ttk

    try:
        root.winfo_toplevel().iconphoto(True, tk.PhotoImage(file=asset("icon.png")))
    except tk.TclError:
        pass  # icon is cosmetic; never block startup on it
    root.configure(bg=BG)
    st = ttk.Style(root)
    st.theme_use("clam")
    st.configure(".", background=BG, foreground=TXT, fieldbackground="white", font=(FONT, 10), bordercolor=LINE,
                 lightcolor=LINE, darkcolor=LINE, troughcolor=SOFT, focuscolor=BLUE)
    # buttons: primary (default), Ghost (white), Danger
    st.configure("TButton", background=BLUE, foreground="white", borderwidth=0, padding=(14, 7), font=(FONT, 10, "bold"))
    st.map("TButton", background=[("disabled", "#b9b3dd"), ("pressed", DEEP), ("active", NAVY)], foreground=[("disabled", "white")])
    st.configure("Ghost.TButton", background="white", foreground=NAVY, borderwidth=1, bordercolor=LINE, padding=(12, 6), font=(FONT, 10))
    st.map("Ghost.TButton", background=[("pressed", "#e9e5f8"), ("active", SOFT)], foreground=[("disabled", "#b0aacb")], bordercolor=[("active", "#cfc8ee")])
    st.configure("Danger.TButton", background="white", foreground=BAD, borderwidth=1, bordercolor="#f3c5c5", padding=(12, 6), font=(FONT, 10))
    st.map("Danger.TButton", background=[("pressed", "#fbdcdc"), ("active", "#fdeeee")])
    st.configure("TEntry", padding=(8, 6), bordercolor=LINE, lightcolor=LINE)
    st.map("TEntry", bordercolor=[("focus", BLUE)], lightcolor=[("focus", BLUE)])
    st.configure("TCombobox", padding=(6, 4), arrowsize=14)
    st.map("TCombobox", fieldbackground=[("readonly", "white")], bordercolor=[("focus", BLUE)])
    st.configure("TCheckbutton", background=BG, foreground=TXT)
    st.configure("Card.TCheckbutton", background=CARD)
    st.configure("TNotebook", background=BG, borderwidth=0, tabmargins=(12, 8, 12, 0))
    st.configure("TNotebook.Tab", background=BG, foreground=MUTED, padding=(16, 8), borderwidth=0, font=(FONT, 10, "bold"))
    st.map("TNotebook.Tab", background=[("selected", CARD), ("active", "#ebe8f6")], foreground=[("selected", NAVY)],
           lightcolor=[("selected", CARD)], expand=[("selected", (0, 0, 0, 0))])
    st.configure("TFrame", background=BG)
    st.configure("Card.TFrame", background=CARD)
    st.configure("TLabel", background=BG, foreground=TXT)
    st.configure("Card.TLabel", background=CARD)
    st.configure("Muted.TLabel", background=BG, foreground=MUTED, font=(FONT, 9))
    st.configure("CardMuted.TLabel", background=CARD, foreground=MUTED, font=(FONT, 9))
    st.configure("Title.TLabel", background=CARD, foreground=TXT, font=(FONT, 15, "bold"))
    st.configure("H.TLabel", background=CARD, foreground=TXT, font=(FONT, 11, "bold"))
    st.configure("Treeview", rowheight=32, background="white", fieldbackground="white", borderwidth=0, font=(FONT, 10))
    st.configure("Treeview.Heading", background=SOFT, foreground=MUTED, relief="flat", borderwidth=0, padding=(8, 7), font=(FONT, 9, "bold"))
    st.map("Treeview.Heading", background=[("active", "#ece9f7")])
    st.map("Treeview", background=[("selected", "#e6e0ff")], foreground=[("selected", NAVY)])
    st.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])  # no sunken border
    st.configure("Vertical.TScrollbar", background=SOFT, bordercolor=BG, arrowsize=0, troughcolor=BG, gripcount=0)
    st.map("Vertical.TScrollbar", background=[("active", "#d9d4ef")])
    st.configure("TPanedwindow", background=BG)

    bar = tk.Frame(root, bg=NAVY, height=54)
    bar.pack(fill="x", side="top")
    bar.pack_propagate(False)
    try:
        bar.logo = tk.PhotoImage(file=asset("logo.png"))  # keep a reference or Tk drops the image
        tk.Label(bar, image=bar.logo, bg=NAVY, bd=0).pack(side="left", padx=(14, 0))
    except tk.TclError:
        tk.Label(bar, text="updown", fg="white", bg=NAVY, font=(FONT, 18, "bold")).pack(side="left", padx=(16, 0))
    tk.Label(bar, text=subtitle.upper(), fg=LILAC, bg=NAVY, font=(FONT, 8, "bold")).pack(side="left", padx=10, pady=(8, 0))
    return bar


class StatusPill:
    """Rounded-looking connection badge for the header bar: set('Conectado', 'ok'|'bad'|'warn')."""
    COLORS = {"ok": ("#1f7a4d", "#bff3d6"), "bad": ("#7a1f2e", "#ffd2d2"), "warn": ("#6b4a12", "#ffe3a8")}

    def __init__(self, bar):
        import tkinter as tk
        self.w = tk.Label(bar, font=(FONT, 9, "bold"), padx=10, pady=3, bd=0)
        self.w.pack(side="right", padx=12)

    def set(self, text, kind="ok"):
        bg, fg = self.COLORS[kind]
        self.w.config(text="● " + text, bg=bg, fg=fg)


def header_button(bar, text, command):
    """Flat button that sits on the navy header bar."""
    import tkinter as tk
    b = tk.Label(bar, text=text, bg=NAVY, fg="#cfc8f5", font=(FONT, 10), padx=10, pady=4, cursor="hand2")
    b.bind("<Button-1>", lambda e: command())
    b.bind("<Enter>", lambda e: b.config(fg="white", bg="#2a169b"))
    b.bind("<Leave>", lambda e: b.config(fg="#cfc8f5", bg=NAVY))
    b.pack(side="right", padx=(0, 6))
    return b


def card(parent, **pack):
    """White panel with a thin border; returns the inner frame."""
    import tkinter as tk
    outer = tk.Frame(parent, bg=LINE, bd=0)
    outer.pack(**pack)
    inner = tk.Frame(outer, bg=CARD)
    inner.pack(fill="both", expand=True, padx=1, pady=1)
    return inner


def stripe(tree):
    """Zebra rows + status colors for a Treeview; call after inserting rows."""
    tree.tag_configure("odd", background="#faf9fe")
    tree.tag_configure("off", foreground="#9b96b8")
    tree.tag_configure("aberto", foreground=BAD)
    tree.tag_configure("em_atendimento", foreground=WARN)
    tree.tag_configure("fechado", foreground="#9b96b8")
    for n, iid in enumerate(tree.get_children()):
        tags = [t for t in tree.item(iid, "tags") if t != "odd"]
        tree.item(iid, tags=tags + (["odd"] if n % 2 else []))


class ChatView:
    """Scrollable conversation with real bubbles: mine on the right (blue), theirs on the left (white)."""

    def __init__(self, parent, empty="Nenhuma mensagem ainda"):
        import tkinter as tk
        from tkinter import ttk
        self.frame = tk.Frame(parent, bg=SOFT, highlightthickness=1, highlightbackground=LINE)
        self.text = tk.Text(self.frame, height=4, bg=SOFT, bd=0, highlightthickness=0, state="disabled", cursor="arrow", padx=12, pady=10, wrap="word",
                            font=(FONT, 10))
        sb = ttk.Scrollbar(self.frame, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.text.pack(side="left", fill="both", expand=True)
        self.text.tag_configure("me", justify="right", spacing3=10)
        self.text.tag_configure("them", justify="left", spacing3=10)
        self.text.tag_configure("system", justify="center", spacing3=10)
        self.empty, self.labels = empty, []
        self.text.bind("<Configure>", lambda e: self._rewrap())
        self.clear()

    def pack(self, **kw):
        self.frame.pack(**kw)

    def _scroll(self, e):
        self.text.yview_scroll(int(-e.delta / 120) or (-1 if e.num == 4 else 1), "units")

    def _wrap(self):
        return max(160, int(self.text.winfo_width() * 0.68))

    def _rewrap(self):
        w = self._wrap()
        for lb in self.labels:
            lb.config(wraplength=w)

    def clear(self):
        self.text.config(state="normal")
        self.text.delete("1.0", "end")
        for lb in self.labels:
            lb.master.destroy()
        self.labels = []
        self.text.insert("end", self.empty + "\n", "system")
        self.text.tag_add("hint", "1.0", "end")
        self.text.tag_configure("hint", foreground=MUTED)
        self.text.config(state="disabled")
        self.count = 0

    def add(self, who, text, when="", side="them"):
        import tkinter as tk
        self.text.config(state="normal")
        if self.count == 0:
            self.text.delete("1.0", "end")
        self.count += 1
        mine = side == "me"
        box = tk.Frame(self.text, bg=SOFT)
        bub = tk.Label(box, text=text, justify="left", anchor="w", wraplength=self._wrap(), font=(FONT, 10), padx=12, pady=7,
                       bg=BLUE if mine else CARD, fg="white" if mine else TXT,
                       highlightthickness=0 if mine else 1, highlightbackground=LINE)
        bub.pack(anchor="e" if mine else "w")
        meta = tk.Label(box, text=" · ".join(x for x in (who, when) if x), font=(FONT, 8), fg=MUTED, bg=SOFT)
        meta.pack(anchor="e" if mine else "w", pady=(2, 0))
        for w in (box, bub, meta):
            w.bind("<MouseWheel>", self._scroll)
            w.bind("<Button-4>", self._scroll)
            w.bind("<Button-5>", self._scroll)
        self.labels.append(bub)
        start = self.text.index("end-1c")
        self.text.window_create("end", window=box)
        self.text.insert("end", "\n")
        self.text.tag_add("me" if mine else ("system" if side == "system" else "them"), start, "end-1c")
        self.text.config(state="disabled")
        self.text.see("end")


def when(iso):
    """'2026-12-10T15:03:00.000Z' -> '10/12 15:03' (local time)."""
    import datetime
    try:
        return datetime.datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone().strftime("%d/%m %H:%M")
    except (ValueError, AttributeError):
        return ""
