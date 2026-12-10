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


# ---------------- UpDown visual identity (dark, neon accents) ----------------
NAVY, DEEP, BLUE, CYAN, LILAC = "#1b0688", "#01017a", "#2100cf", "#00bff2", "#c16ffd"
BG, SIDE, CARD, SOFT, LINE = "#08071f", "#0c0a2b", "#121038", "#0b0926", "#27225f"
TXT, MUTED, HOVER, SEL = "#eceaff", "#8f8ac0", "#1a1650", "#1e1a5c"
OK, BAD, WARN = "#22c55e", "#ef4444", "#f59e0b"
FONT = "Segoe UI"
# nav icons: Segoe MDL2 Assets glyphs on Windows, plain symbols elsewhere
ICONS = {"home": ("", "⌂"), "chat": ("", "✉"), "ticket": ("", "☰"), "pc": ("", "▭"), "out": ("", "⏻")}


def asset(name):
    # PyInstaller --onefile unpacks --add-data files under sys._MEIPASS
    return os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))), "assets", name)


def style(root):
    """Window icon + dark ttk theme. Safe to call once per root."""
    import tkinter as tk
    from tkinter import ttk

    try:
        root.winfo_toplevel().iconphoto(True, tk.PhotoImage(file=asset("icon.png")))
    except tk.TclError:
        pass  # icon is cosmetic; never block startup on it
    root.configure(bg=BG)
    for k, v in (("*TCombobox*Listbox.background", SOFT), ("*TCombobox*Listbox.foreground", TXT), ("*TCombobox*Listbox.selectBackground", BLUE),
                 ("*TCombobox*Listbox.font", (FONT, 10)), ("*Text.insertBackground", TXT)):
        root.option_add(k, v)
    st = ttk.Style(root)
    st.theme_use("clam")
    st.configure(".", background=BG, foreground=TXT, fieldbackground=SOFT, font=(FONT, 10), bordercolor=LINE, insertcolor=TXT,
                 lightcolor=LINE, darkcolor=LINE, troughcolor=SOFT, focuscolor=CYAN, selectbackground=BLUE, selectforeground="white")
    # buttons: TButton (primary), Accent (cyan call to action), Ghost (outline), Danger
    st.configure("TButton", background=BLUE, foreground="white", borderwidth=0, padding=(16, 8), font=(FONT, 10, "bold"))
    st.map("TButton", background=[("disabled", "#2c2870"), ("pressed", DEEP), ("active", "#3a1df0")], foreground=[("disabled", MUTED)])
    st.configure("Accent.TButton", background=CYAN, foreground="#04112b", padding=(18, 8))
    st.map("Accent.TButton", background=[("disabled", "#1d4f63"), ("pressed", "#0098c2"), ("active", "#3fd3ff")])
    st.configure("Ghost.TButton", background=CARD, foreground=TXT, borderwidth=1, bordercolor=LINE, padding=(14, 7), font=(FONT, 10))
    st.map("Ghost.TButton", background=[("pressed", SEL), ("active", HOVER)], foreground=[("disabled", MUTED)], bordercolor=[("active", "#4a42a8")])
    st.configure("Danger.TButton", background=CARD, foreground="#ff8a8a", borderwidth=1, bordercolor="#5c2440", padding=(14, 7), font=(FONT, 10))
    st.map("Danger.TButton", background=[("pressed", "#3a1222"), ("active", "#2a1030")])
    st.configure("TEntry", padding=(10, 7), fieldbackground=SOFT, foreground=TXT, bordercolor=LINE, lightcolor=SOFT, darkcolor=SOFT)
    st.map("TEntry", bordercolor=[("focus", CYAN)], lightcolor=[("focus", CYAN)])
    st.configure("TCombobox", padding=(8, 5), arrowsize=14, fieldbackground=SOFT, background=CARD, foreground=TXT, arrowcolor=CYAN)
    st.map("TCombobox", fieldbackground=[("readonly", SOFT)], foreground=[("readonly", TXT)], bordercolor=[("focus", CYAN)],
           selectbackground=[("readonly", SOFT)], selectforeground=[("readonly", TXT)])
    st.configure("TCheckbutton", background=BG, foreground=TXT, indicatorbackground=SOFT, indicatorforeground=CYAN)
    st.map("TCheckbutton", background=[("active", BG)], indicatorbackground=[("selected", SOFT)])
    st.configure("Card.TCheckbutton", background=CARD)
    st.map("Card.TCheckbutton", background=[("active", CARD)])
    st.configure("TFrame", background=BG)
    st.configure("Card.TFrame", background=CARD)
    st.configure("TLabel", background=BG, foreground=TXT)
    st.configure("Card.TLabel", background=CARD, foreground=TXT)
    st.configure("Muted.TLabel", background=BG, foreground=MUTED, font=(FONT, 9))
    st.configure("CardMuted.TLabel", background=CARD, foreground=MUTED, font=(FONT, 9))
    st.configure("Title.TLabel", background=CARD, foreground=TXT, font=(FONT, 16, "bold"))
    st.configure("H.TLabel", background=CARD, foreground=TXT, font=(FONT, 11, "bold"))
    st.configure("Treeview", rowheight=36, background=CARD, fieldbackground=CARD, foreground=TXT, borderwidth=0, font=(FONT, 10))
    st.configure("Treeview.Heading", background=SOFT, foreground=MUTED, relief="flat", borderwidth=0, padding=(10, 8), font=(FONT, 8, "bold"))
    st.map("Treeview.Heading", background=[("active", HOVER)])
    st.map("Treeview", background=[("selected", SEL)], foreground=[("selected", CYAN)])
    st.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])  # no sunken border
    st.configure("Vertical.TScrollbar", background=LINE, bordercolor=SOFT, arrowsize=0, troughcolor=SOFT, gripcount=0, lightcolor=LINE, darkcolor=LINE)
    st.map("Vertical.TScrollbar", background=[("active", "#3d3690")])
    return st


def gradient(parent, height=2):
    """Thin cyan -> lilac neon line."""
    import tkinter as tk
    c = tk.Canvas(parent, height=height, bg=BG, highlightthickness=0, bd=0)

    def draw(e):
        c.delete("all")
        n = 48
        a, b = [int(CYAN[i:i + 2], 16) for i in (1, 3, 5)], [int(LILAC[i:i + 2], 16) for i in (1, 3, 5)]
        for i in range(n):
            col = "#%02x%02x%02x" % tuple(int(a[k] + (b[k] - a[k]) * i / (n - 1)) for k in range(3))
            c.create_rectangle(e.width * i / n, 0, e.width * (i + 1) / n + 1, height, fill=col, width=0)
    c.bind("<Configure>", draw)
    return c


def logo(parent, bg):
    import tkinter as tk
    try:
        img = tk.PhotoImage(file=asset("logo.png"))
        lb = tk.Label(parent, image=img, bg=bg, bd=0)
        lb.image = img  # keep a reference or Tk drops the image
    except tk.TclError:
        lb = tk.Label(parent, text="updown", fg="white", bg=bg, font=(FONT, 18, "bold"))
    return lb


def brand(root, subtitle):
    """Theme + a slim header bar with the logo, for dialogs and small windows. Returns the bar."""
    import tkinter as tk
    style(root)
    bar = tk.Frame(root, bg=SIDE, height=60)
    bar.pack(fill="x", side="top")
    bar.pack_propagate(False)
    logo(bar, SIDE).pack(side="left", padx=(16, 0))
    tk.Label(bar, text=subtitle.upper(), fg=LILAC, bg=SIDE, font=(FONT, 8, "bold")).pack(side="left", padx=12, pady=(10, 0))
    gradient(root).pack(fill="x", side="top")
    return bar


class StatusPill:
    """Connection badge: set('Conectado', 'ok'|'bad'|'warn'). compact() shows only the dot."""
    COLORS = {"ok": ("#0d2b22", "#4ade80"), "bad": ("#33101c", "#f87171"), "warn": ("#2f2410", "#fbbf24")}

    def __init__(self, parent, bg=SIDE, **pack):
        import tkinter as tk
        self.w = tk.Label(parent, font=(FONT, 9, "bold"), padx=10, pady=4, bd=0)
        self.w.pack(**(pack or {"side": "right", "padx": 12}))
        self.text, self.kind, self.small = "", "ok", False

    def set(self, text, kind="ok"):
        self.text, self.kind = text, kind
        bg, fg = self.COLORS[kind]
        self.w.config(text="●" if self.small else "●  " + text, bg=bg, fg=fg)

    def compact(self, small):
        if small != self.small:
            self.small = small
            self.set(self.text, self.kind)


def clickable(widgets, command, hover=None):
    """Bind click (and optional hover in/out callbacks) on a widget and its children."""
    for w in widgets:
        w.bind("<Button-1>", lambda e: command())
        w.configure(cursor="hand2")
        if hover:
            w.bind("<Enter>", lambda e: hover(True))
            w.bind("<Leave>", lambda e: hover(False))


def card(parent, **pack):
    """Dark surface panel with a thin border; returns the inner frame."""
    import tkinter as tk
    outer = tk.Frame(parent, bg=LINE, bd=0)
    outer.pack(**pack)
    inner = tk.Frame(outer, bg=CARD)
    inner.pack(fill="both", expand=True, padx=1, pady=1)
    inner.outer = outer
    return inner


def tile(parent, icon, title, text, command, accent=CYAN):
    """Large clickable action card (icon, title, description)."""
    import tkinter as tk
    box = tk.Frame(parent, bg=LINE)
    inner = tk.Frame(box, bg=CARD)
    inner.pack(fill="both", expand=True, padx=1, pady=1)
    bar = tk.Frame(inner, bg=accent, width=3)
    bar.pack(side="left", fill="y")
    ic = tk.Label(inner, text=icon_char(icon), bg=CARD, fg=accent, font=icon_font(18))
    ic.pack(side="left", padx=(16, 10), pady=16, anchor="n")
    col = tk.Frame(inner, bg=CARD)
    col.pack(side="left", fill="both", expand=True, pady=14, padx=(0, 14))
    t = tk.Label(col, text=title, bg=CARD, fg=TXT, font=(FONT, 11, "bold"), anchor="w")
    t.pack(fill="x")
    d = tk.Label(col, text=text, bg=CARD, fg=MUTED, font=(FONT, 9), anchor="w", justify="left", wraplength=220)
    d.pack(fill="x")
    parts = (inner, ic, col, t, d)

    def hover(on):
        for w in parts:
            w.config(bg=HOVER if on else CARD)
        box.config(bg=accent if on else LINE)
    clickable(parts, command, hover)
    box.wrap = d
    return box


def stat(parent, label, color=CYAN):
    """Small metric card; returns (frame, set_value)."""
    import tkinter as tk
    box = tk.Frame(parent, bg=LINE)
    inner = tk.Frame(box, bg=CARD)
    inner.pack(fill="both", expand=True, padx=1, pady=1)
    v = tk.Label(inner, text="0", bg=CARD, fg=color, font=(FONT, 20, "bold"), anchor="w")
    v.pack(fill="x", padx=16, pady=(10, 0))
    tk.Label(inner, text=label.upper(), bg=CARD, fg=MUTED, font=(FONT, 8, "bold"), anchor="w").pack(fill="x", padx=16, pady=(0, 12))
    return box, lambda n: v.config(text=str(n))


_icon_font = None


def icon_font(size=13):
    global _icon_font
    if _icon_font is None:
        import tkinter.font as tkf
        _icon_font = "Segoe MDL2 Assets" in tkf.families()
    return ("Segoe MDL2 Assets", size) if _icon_font else (FONT, size)


def icon_char(name):
    icon_font()
    return ICONS[name][0 if _icon_font else 1]


class Shell:
    """App frame: collapsible sidebar navigation + page header with per-page actions.

    page(key, title, icon) -> (body, actions). select(key), badge(key, text). Callbacks in on_resize get the main width.
    """
    COMPACT = 860

    def __init__(self, root, subtitle):
        import tkinter as tk
        style(root)
        self.root, self.pages, self.current, self.on_select, self.on_resize, self.compact = root, {}, None, None, [], None
        self.side = tk.Frame(root, bg=SIDE, width=220)
        self.side.pack(side="left", fill="y")
        self.side.pack_propagate(False)
        tk.Frame(root, bg=LINE, width=1).pack(side="left", fill="y")
        self.logo = logo(self.side, SIDE)
        self.logo.pack(anchor="w", padx=18, pady=(20, 2))
        try:
            self.mini = tk.PhotoImage(file=asset("icon.png")).subsample(8)  # 256 -> 32 px for the collapsed bar
        except tk.TclError:
            self.mini = None
        self.sub = tk.Label(self.side, text=subtitle.upper(), bg=SIDE, fg=LILAC, font=(FONT, 8, "bold"))
        self.sub.pack(anchor="w", padx=21, pady=(0, 22))
        self.nav = tk.Frame(self.side, bg=SIDE)
        self.nav.pack(fill="x")
        self.footer = tk.Frame(self.side, bg=SIDE)
        self.footer.pack(side="bottom", fill="x", padx=12, pady=14)

        main = tk.Frame(root, bg=BG)
        main.pack(side="left", fill="both", expand=True)
        gradient(main).pack(fill="x")
        self.top = tk.Frame(main, bg=BG)  # banners go here
        self.top.pack(fill="x")
        head = tk.Frame(main, bg=BG)
        head.pack(fill="x", padx=26, pady=(20, 14))
        self.head = head
        self.actions = tk.Frame(head, bg=BG)
        self.actions.pack(side="right")  # packed first so a long title never squeezes the buttons
        self.titles = titles = tk.Frame(head, bg=BG)
        titles.pack(side="left", fill="x", expand=True)
        self.title = tk.Label(titles, bg=BG, fg=TXT, font=(FONT, 18, "bold"), anchor="w")
        self.title.pack(fill="x")
        self.subtitle = tk.Label(titles, bg=BG, fg=MUTED, font=(FONT, 9), anchor="w")
        self.subtitle.pack(fill="x")
        self.content = tk.Frame(main, bg=BG)
        self.content.pack(fill="both", expand=True, padx=26, pady=(0, 22))
        main.bind("<Configure>", self._resize)

    def page(self, key, title, icon, subtitle=""):
        import tkinter as tk
        item = tk.Frame(self.nav, bg=SIDE)
        item.pack(fill="x", padx=10, pady=2)
        ind = tk.Frame(item, bg=SIDE, width=3)
        ind.pack(side="left", fill="y")
        ic = tk.Label(item, text=icon_char(icon), bg=SIDE, fg=MUTED, font=icon_font(13), width=2)
        ic.pack(side="left", padx=(12, 8), pady=10)
        tx = tk.Label(item, text=title, bg=SIDE, fg=MUTED, font=(FONT, 10, "bold"), anchor="w")
        tx.pack(side="left", fill="x", expand=True)
        bd = tk.Label(item, text="", bg=SIDE, fg="#04112b", font=(FONT, 8, "bold"), padx=6)
        body = tk.Frame(self.content, bg=BG)
        actions = tk.Frame(self.actions, bg=BG)
        p = self.pages[key] = {"item": item, "ind": ind, "ic": ic, "tx": tx, "bd": bd, "body": body, "actions": actions,
                               "title": title, "subtitle": subtitle, "badge": ""}
        clickable((item, ic, tx, bd), lambda: self.select(key), lambda on: self._paint(key, on))
        if self.current is None:
            self.select(key)
        return body, actions

    def _paint(self, key, hover=False):
        p, on = self.pages[key], key == self.current
        bg = SEL if on else HOVER if hover else SIDE
        for w in (p["item"], p["ic"], p["tx"]):
            w.config(bg=bg)
        p["ind"].config(bg=CYAN if on else bg)
        p["ic"].config(fg=CYAN if on else TXT if hover else MUTED)
        p["tx"].config(fg="white" if on or hover else MUTED)

    def select(self, key):
        old, self.current = self.current, key
        for k, p in self.pages.items():
            if k != key:
                p["body"].pack_forget()
                p["actions"].pack_forget()
            self._paint(k)
        p = self.pages[key]
        p["body"].pack(fill="both", expand=True)
        p["actions"].pack(side="right")
        self.title.config(text=p["title"])
        self.subtitle.config(text=p["subtitle"])
        if self.compact is not None:  # after the first layout: re-check where this page's buttons fit
            self._head(self.head.master.winfo_width())
        if old != key and self.on_select:
            self.on_select(key)

    def _head(self, width):
        """Page buttons go under the title when they would take more than half the width."""
        self.actions.update_idletasks()
        under = self.actions.winfo_reqwidth() > width * 0.5
        self.actions.pack_configure(side="bottom" if under else "right", anchor="w", pady=(10, 0) if under else 0)
        self.subtitle.config(wraplength=max(150, width - 70 - (0 if under else self.actions.winfo_reqwidth())), justify="left")

    def set_subtitle(self, key, text):
        self.pages[key]["subtitle"] = text
        if key == self.current:
            self.subtitle.config(text=text)

    def badge(self, key, text):
        p = self.pages[key]
        p["badge"] = str(text or "")
        if p["badge"]:
            p["bd"].config(text=p["badge"], bg=CYAN if p["badge"] != "●" else SIDE, fg="#04112b" if p["badge"] != "●" else LILAC)
            p["bd"].pack(side="right", padx=(0, 10))
        else:
            p["bd"].pack_forget()

    def _resize(self, e):
        compact = self.root.winfo_width() < self.COMPACT
        if compact != self.compact:
            self.compact = compact
            self.side.config(width=74 if compact else 220)
            for p in self.pages.values():
                if compact:
                    p["tx"].pack_forget()
                else:
                    p["tx"].pack(side="left", fill="x", expand=True, after=p["ic"])
            if compact and self.mini:
                self.logo.config(image=self.mini)
                self.logo.pack_configure(padx=20)
                self.sub.pack_forget()
            else:
                self.logo.config(image=self.logo.image) if hasattr(self.logo, "image") else None
                self.logo.pack_configure(padx=18)
                self.sub.pack(anchor="w", padx=21, pady=(0, 22), after=self.logo)
        self._head(e.width)
        for cb in self.on_resize:
            cb(e.width)


def stripe(tree):
    """Alternate row shading + status colors for a Treeview; call after inserting rows."""
    tree.tag_configure("odd", background="#15123f")
    tree.tag_configure("off", foreground="#6f6a9f")
    tree.tag_configure("aberto", foreground="#ff8a8a")
    tree.tag_configure("em_atendimento", foreground="#fbbf24")
    tree.tag_configure("fechado", foreground="#6f6a9f")
    tree.tag_configure("live", foreground=CYAN)
    for n, iid in enumerate(tree.get_children()):
        tags = [t for t in tree.item(iid, "tags") if t != "odd"]
        tree.item(iid, tags=tags + (["odd"] if n % 2 else []))


class ChatView:
    """Scrollable conversation with real bubbles: mine on the right (blue), theirs on the left."""

    def __init__(self, parent, empty="Nenhuma mensagem ainda"):
        import tkinter as tk
        from tkinter import ttk
        self.frame = tk.Frame(parent, bg=SOFT, highlightthickness=1, highlightbackground=LINE)
        self.text = tk.Text(self.frame, height=4, bg=SOFT, fg=TXT, bd=0, highlightthickness=0, state="disabled", cursor="arrow", padx=14, pady=12,
                            wrap="word", font=(FONT, 10))
        sb = ttk.Scrollbar(self.frame, orient="vertical", command=self.text.yview)
        self.text.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.text.pack(side="left", fill="both", expand=True)
        self.text.tag_configure("me", justify="right", spacing3=12)
        self.text.tag_configure("them", justify="left", spacing3=12)
        self.text.tag_configure("system", justify="center", spacing3=12)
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
        self.text.insert("end", "\n" + self.empty + "\n", "system")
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
        bub = tk.Label(box, text=text, justify="left", anchor="w", wraplength=self._wrap(), font=(FONT, 10), padx=14, pady=8,
                       bg=BLUE if mine else "#1b1852", fg="white" if mine else TXT,
                       highlightthickness=1, highlightbackground="#4a35ff" if mine else LINE)
        bub.pack(anchor="e" if mine else "w")
        meta = tk.Label(box, text=" · ".join(x for x in (who, when) if x), font=(FONT, 8), fg=MUTED, bg=SOFT)
        meta.pack(anchor="e" if mine else "w", pady=(3, 0))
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


def entry_row(parent, on_send, label="Enviar", bg=BG):
    """Message composer: entry + send button."""
    import tkinter as tk
    from tkinter import ttk
    row = tk.Frame(parent, bg=bg)
    row.pack(fill="x", pady=(10, 0))
    e = ttk.Entry(row)
    e.pack(side="left", fill="x", expand=True, ipady=2)
    e.bind("<Return>", lambda _: on_send())
    ttk.Button(row, text=label, command=on_send).pack(side="left", padx=(8, 0))
    return e


def when(iso):
    """'2026-12-10T15:03:00.000Z' -> '10/12 15:03' (local time)."""
    import datetime
    try:
        return datetime.datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone().strftime("%d/%m %H:%M")
    except (ValueError, AttributeError):
        return ""
