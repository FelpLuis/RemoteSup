"""Shared by the agent and the admin app: config paths and a self-reconnecting WebSocket link."""
import glob
import hashlib
import functools
import json
import os
import ssl
import sys
import threading
import subprocess
import time
import urllib.request

import websocket  # websocket-client

if sys.platform == "win32":
    try:  # crisp text on scaled displays (125%, 150%...) instead of Windows stretching a blurry bitmap
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass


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
    return _ssl_context(pinned_cert())


@functools.lru_cache(maxsize=4)
def _ssl_context(data):  # building a context loads the system CA store: slow on Windows, so reuse it per pinned cert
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
NEON = "#1479b8"  # focused window border
OK, BAD, WARN = "#22c55e", "#ef4444", "#f59e0b"
FONT = "Segoe UI"
# nav icons: Segoe MDL2 Assets glyphs on Windows, plain symbols elsewhere
ICONS = {"home": ("", "⌂"), "chat": ("", "✉"), "ticket": ("", "☰"), "pc": ("", "▭"), "out": ("", "⏻"), "bell": ("\ue7ed", "⚑"),
         "min": ("", "—"), "max": ("", "□"), "restore": ("", "❐"), "close": ("", "✕")}


def asset(name):
    # PyInstaller --onefile unpacks --add-data files under sys._MEIPASS
    return os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))), "assets", name)


_scale = None


def px(n):
    """Design pixels (96 dpi) -> screen pixels, so sizes keep their proportion to the text on scaled displays."""
    global _scale
    if _scale is None:
        import tkinter as tk
        _scale = tk._default_root.winfo_fpixels("1i") / 96
    return int(n * _scale)


_imgs = []  # PhotoImages used by ttk styles; Tk drops images nobody references


def rounded(w, h, r, fill, outline=None, corner=None):
    """Anti-aliased rounded rectangle as a PhotoImage. corner: color behind the corners (None = transparent)."""
    from PIL import Image, ImageDraw, ImageTk
    ss = 4  # draw big and shrink: smooth corners
    im = Image.new("RGBA", (w * ss, h * ss), corner or (0, 0, 0, 0))
    ImageDraw.Draw(im).rounded_rectangle((0, 0, w * ss - 1, h * ss - 1), r * ss, fill=fill, outline=outline, width=ss if outline else 0)
    img = ImageTk.PhotoImage(im.resize((w, h), Image.LANCZOS))
    _imgs.append(img)
    return img


def _element(st, name, r, states, **kw):
    """ttk image element stretched 9-slice style; states: [(statespec or '', fill, outline)], the first is the default."""
    size = 2 * r + 124  # Tk fills a stretched element by tiling its middle: a tiny middle means thousands of draws per big card
    imgs = [(spec, rounded(size, size, r, fill, line, kw.get("corner"))) for spec, fill, line in states]
    st.element_create(name, "image", imgs[0][1], *[(spec, img) for spec, img in imgs[1:]], border=r + 1, padding=3, sticky="nsew",
                      width=2 * r + 4, height=2 * r + 4)  # minimum size stays small; the big image is only for fast tiling  # padding: inner room, separate from the stretch border


def style(root):
    """Window icon + dark ttk theme with rounded buttons, fields and cards. Safe to call once per root.

    Rounded corners are transparent: ttk paints the style's background behind them, so widgets that sit on a
    card use the "C." variant of a style (C.TButton, C.Accent.TButton, C.TEntry...)."""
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
    if "UD.btn" in st.element_names():
        return st  # second root/toplevel: theme already built
    st.theme_use("clam")
    st.configure(".", background=BG, foreground=TXT, fieldbackground=SOFT, font=(FONT, 10), bordercolor=LINE, insertcolor=TXT,
                 lightcolor=LINE, darkcolor=LINE, troughcolor=SOFT, focuscolor=CYAN, selectbackground=BLUE, selectforeground="white")
    # buttons: TButton (primary), Accent (cyan call to action), Ghost (outline), Danger; focus gets a cyan ring
    label = [("Button.padding", {"sticky": "nsew", "children": [("Button.label", {"sticky": "nsew"})]})]
    for name, normal, hover, pressed, line, fg in (
            ("TButton", BLUE, "#3a1df0", DEEP, None, "white"),
            ("Accent.TButton", CYAN, "#3fd3ff", "#0098c2", None, "#04112b"),
            ("Ghost.TButton", CARD, HOVER, SEL, LINE, TXT),
            ("Danger.TButton", CARD, "#2a1030", "#3a1222", "#5c2440", "#ff8a8a")):
        el = "UD." + name.split(".")[0].lower() if "." in name else "UD.btn"
        _element(st, el, 10, [("", normal, line), ("disabled", "#2c2870" if not line else CARD, line or "#2c2870"), ("pressed", pressed, line),
                             ("active", hover, "#4a42a8" if line else None), ("focus", normal, CYAN)])
        st.layout(name, [(el, {"sticky": "nsew", "children": label})])
        st.configure(name, foreground=fg, background=BG, padding=(16, 6), font=(FONT, 10, "bold" if not line else "normal"))
        st.map(name, foreground=[("disabled", MUTED)])
        st.configure("C." + name, background=CARD)
        st.configure("S." + name, background=SIDE)
    # text fields
    _element(st, "UD.field", 10, [("", SOFT, LINE), ("focus", SOFT, CYAN), ("disabled", BG, LINE)])
    st.layout("TEntry", [("UD.field", {"sticky": "nsew", "children": [("Entry.padding", {"sticky": "nsew", "children": [("Entry.textarea", {"sticky": "nsew"})]})]})])
    st.configure("TEntry", padding=(10, 6), background=BG, foreground=TXT)
    st.configure("C.TEntry", background=CARD)
    for bg, prefix in ((BG, ""), (CARD, "C.")):  # opaque corners: the arrow box needs background=SOFT
        el = f"UD.{prefix}combo"
        _element(st, el, 10, [("", SOFT, LINE), ("focus", SOFT, CYAN)], corner=bg)
        st.layout(prefix + "TCombobox", [(el, {"sticky": "nsew", "children": [
            ("Combobox.downarrow", {"side": "right", "sticky": "ns"}),
            ("Combobox.padding", {"sticky": "nsew", "children": [("Combobox.textarea", {"sticky": "nsew"})]})]})])
        st.configure(prefix + "TCombobox", padding=(10, 4, 6, 4), arrowsize=14, background=SOFT, fieldbackground=SOFT, foreground=TXT,
                     arrowcolor=CYAN, bordercolor=SOFT, lightcolor=SOFT, darkcolor=SOFT)
        st.map(prefix + "TCombobox", fieldbackground=[("readonly", SOFT)], foreground=[("readonly", TXT)], background=[("active", SOFT)],
               selectbackground=[("readonly", SOFT)], selectforeground=[("readonly", TXT)])
    st.configure("TCheckbutton", background=BG, foreground=TXT, indicatorbackground=SOFT, indicatorforeground=CYAN)
    st.map("TCheckbutton", background=[("active", BG)], indicatorbackground=[("selected", SOFT)])
    st.configure("Card.TCheckbutton", background=CARD)
    st.map("Card.TCheckbutton", background=[("active", CARD)])
    # surfaces: Round (card on the page), Hover (card under the mouse), Soft (chat area), nav items, pills, bubbles
    for el, r, fill, line in (("UD.card", 14, CARD, LINE), ("UD.hover", 14, HOVER, "#4a42a8"), ("UD.soft", 14, SOFT, LINE),
                              ("UD.navon", 10, SEL, None), ("UD.navhover", 10, HOVER, None), ("UD.alert", 12, BAD, None)):
        _element(st, el, r, [("", fill, line)])
    for name, el, bg in (("Round.TFrame", "UD.card", BG), ("Hover.TFrame", "UD.hover", BG), ("Soft.TFrame", "UD.soft", BG),
                         ("C.Soft.TFrame", "UD.soft", CARD), ("NavOn.TFrame", "UD.navon", SIDE), ("NavHover.TFrame", "UD.navhover", SIDE),
                         ("Alert.TFrame", "UD.alert", BG)):
        st.layout(name, [(el, {"sticky": "nsew"})])
        st.configure(name, background=bg)
    st.configure("Nav.TFrame", background=SIDE)
    for kind, (bg, fg) in StatusPill.COLORS.items():
        _element(st, "UD.pill" + kind, 11, [("", bg, None)])
        st.layout(kind + ".Pill.TLabel", [("UD.pill" + kind, {"sticky": "nsew", "children": [("Label.padding", {"sticky": "nsew", "children": [("Label.label", {"sticky": "nsew"})]})]})])
        st.configure(kind + ".Pill.TLabel", background=SIDE, foreground=fg, padding=(9, 2), font=(FONT, 9, "bold"))
    for name, fill, line, fg in (("Me", BLUE, "#4a35ff", "white"), ("Them", "#1b1852", LINE, TXT)):
        _element(st, "UD." + name.lower(), 14, [("", fill, line)])
        st.layout(name + ".Bubble.TLabel", [("UD." + name.lower(), {"sticky": "nsew", "children": [("Label.padding", {"sticky": "nsew", "children": [("Label.label", {"sticky": "nsew"})]})]})])
        st.configure(name + ".Bubble.TLabel", background=SOFT, foreground=fg, padding=(12, 6), font=(FONT, 10))
    st.configure("TFrame", background=BG)
    st.configure("Card.TFrame", background=CARD)
    st.configure("TLabel", background=BG, foreground=TXT)
    st.configure("Card.TLabel", background=CARD, foreground=TXT)
    st.configure("Muted.TLabel", background=BG, foreground=MUTED, font=(FONT, 9))
    st.configure("CardMuted.TLabel", background=CARD, foreground=MUTED, font=(FONT, 9))
    st.configure("Title.TLabel", background=CARD, foreground=TXT, font=(FONT, 16, "bold"))
    st.configure("H.TLabel", background=CARD, foreground=TXT, font=(FONT, 11, "bold"))
    st.configure("Treeview", rowheight=px(38), background=CARD, fieldbackground=CARD, foreground=TXT, borderwidth=0, font=(FONT, 10))
    st.configure("Treeview.Heading", background=CARD, foreground=MUTED, relief="flat", borderwidth=0, padding=(10, 10), font=(FONT, 8, "bold"))
    st.map("Treeview.Heading", background=[("active", CARD)])
    st.map("Treeview", background=[("selected", SEL)], foreground=[("selected", CYAN)])
    st.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])  # no sunken border
    # slim rounded scrollbar thumb
    _element(st, "UD.thumb", 4, [("", LINE, None), ("active", "#3d3690", None)])
    st.layout("Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [("UD.thumb", {"expand": "1", "sticky": "nswe"})]})])
    st.configure("Vertical.TScrollbar", troughcolor=SOFT, bordercolor=SOFT, lightcolor=SOFT, darkcolor=SOFT, gripcount=0, arrowsize=10, width=10)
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
        from tkinter import ttk
        self.w = ttk.Label(parent, style="ok.Pill.TLabel")
        self.w.pack(**(pack or {"side": "right", "padx": 12}))
        self.text, self.kind, self.small = "", "ok", False

    def set(self, text, kind="ok"):
        self.text, self.kind = text, kind
        self.w.config(text="●" if self.small else "●  " + text, style=kind + ".Pill.TLabel")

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


def card(parent, bg=CARD, **pack):
    """Rounded dark panel; returns the inner frame (its .outer is the rounded frame to pack/grid)."""
    import tkinter as tk
    from tkinter import ttk
    outer = ttk.Frame(parent, style="Round.TFrame", padding=7)
    if pack:
        outer.pack(**pack)
    inner = tk.Frame(outer, bg=bg)
    inner.pack(fill="both", expand=True)
    inner.outer = outer
    return inner


def chip(parent, icon, color, bg=CARD, size=44):
    """Icon on a soft rounded tile of its accent color."""
    import tkinter as tk
    rgb = [int(color[i:i + 2], 16) for i in (1, 3, 5)]
    img = rounded(size, size, 12, (*rgb, 46))  # ~18% of the accent over whatever is behind
    lb = tk.Label(parent, image=img, text=icon_char(icon), compound="center", fg=color, bg=bg, font=icon_font(16), bd=0)
    lb.image = img
    return lb


def tile(parent, icon, title, text, command, accent=CYAN):
    """Large clickable action card (icon chip, title, description); lights up under the mouse."""
    import tkinter as tk
    from tkinter import ttk
    box = ttk.Frame(parent, style="Round.TFrame", padding=10)
    ic = chip(box, icon, accent)
    ic.pack(side="left", padx=(8, 14), pady=8, anchor="n")
    col = tk.Frame(box, bg=CARD)
    col.pack(side="left", fill="both", expand=True, pady=8, padx=(0, 8))
    t = tk.Label(col, text=title, bg=CARD, fg=TXT, font=(FONT, 11, "bold"), anchor="w")
    t.pack(fill="x")
    d = tk.Label(col, text=text, bg=CARD, fg=MUTED, font=(FONT, 9), anchor="w", justify="left", wraplength=220)
    d.pack(fill="x", pady=(2, 0))
    arrow = tk.Label(box, text="›", bg=CARD, fg=MUTED, font=(FONT, 18))
    arrow.pack(side="right", padx=(0, 8))
    parts = (ic, col, t, d, arrow)

    def hover(on):
        box.config(style="Hover.TFrame" if on else "Round.TFrame")
        for w in parts:
            w.config(bg=HOVER if on else CARD)
        arrow.config(fg=accent if on else MUTED)
    clickable((box, *parts), command, hover)
    box.wrap = d
    return box


def stat(parent, label, color=CYAN, short=None):
    """Small rounded metric card; returns (frame, set_value). frame.compact(bool) shrinks it for small windows."""
    import tkinter as tk
    from tkinter import ttk
    box = ttk.Frame(parent, style="Round.TFrame", padding=(16, 10))
    v = tk.Label(box, text="0", bg=CARD, fg=color, font=(FONT, 22, "bold"), anchor="w")
    v.pack(fill="x")
    lb = tk.Label(box, text=label.upper(), bg=CARD, fg=MUTED, font=(FONT, 8, "bold"), anchor="w")
    lb.pack(fill="x", pady=(0, 2))

    def compact(on):
        box.config(padding=(12, 4) if on else (16, 10))
        v.config(font=(FONT, 15 if on else 22, "bold"))
        lb.config(text=(short or label if on else label).upper())
    box.compact = compact
    return box, lambda n: v.config(text=str(n))


_icon_font = None


def icon_font(size=13):
    global _icon_font
    if _icon_font is None:
        import tkinter.font as tkf
        fams = set(tkf.families())
        _icon_font = next((f for f in ("Segoe Fluent Icons", "Segoe MDL2 Assets") if f in fams), "")
    return (_icon_font, size) if _icon_font else (FONT, size)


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
        self.side = tk.Frame(root, bg=SIDE, width=px(220))
        self.side.pack(side="left", fill="y")
        self.side.pack_propagate(False)
        tk.Frame(root, bg=LINE, width=1).pack(side="left", fill="y")
        self.logo = logo(self.side, SIDE)
        self.logo.pack(anchor="w", padx=18, pady=(20, 2))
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
        self._width, self._job = None, None
        main.bind("<Configure>", self._schedule)

    def page(self, key, title, icon, subtitle=""):
        import tkinter as tk
        from tkinter import ttk
        item = ttk.Frame(self.nav, style="Nav.TFrame", padding=(4, 0))
        item.pack(fill="x", padx=12, pady=2)
        ic = tk.Label(item, text=icon_char(icon), bg=SIDE, fg=MUTED, font=icon_font(14), width=2)
        ic.pack(side="left", padx=(8, 8), pady=10)
        tx = tk.Label(item, text=title, bg=SIDE, fg=MUTED, font=(FONT, 10, "bold"), anchor="w")
        tx.pack(side="left", fill="x", expand=True)
        bd = ttk.Label(item, text="", style="warn.Pill.TLabel")
        body = tk.Frame(self.content, bg=BG)
        actions = tk.Frame(self.actions, bg=BG)
        self.pages[key] = {"item": item, "ic": ic, "tx": tx, "bd": bd, "body": body, "actions": actions,
                           "title": title, "subtitle": subtitle, "badge": ""}
        clickable((item, ic, tx, bd), lambda: self.select(key), lambda on: self._paint(key, on))
        if self.current is None:
            self.select(key)
        return body, actions

    def _paint(self, key, hover=False):
        p, on = self.pages[key], key == self.current
        p["item"].config(style="NavOn.TFrame" if on else "NavHover.TFrame" if hover else "Nav.TFrame")
        bg = SEL if on else HOVER if hover else SIDE
        for w in (p["ic"], p["tx"]):
            w.config(bg=bg)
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
        acts = self.pages[self.current]["actions"] if self.current else self.actions
        acts.update_idletasks()
        need = acts.winfo_reqwidth() if acts.winfo_children() else 0  # Tk keeps an emptied frame's old size
        under = need > width * 0.5
        self.actions.pack_configure(side="bottom" if under else "right", anchor="w", pady=(10, 0) if under else 0)
        self.subtitle.config(wraplength=max(150, width - 70 - (0 if under else need)), justify="left")

    def set_subtitle(self, key, text):
        self.pages[key]["subtitle"] = text
        if key == self.current:
            self.subtitle.config(text=text)

    def badge(self, key, text):
        """Count pill next to a nav item; "●" is an unread dot."""
        p = self.pages[key]
        p["badge"] = str(text or "")
        if p["badge"]:
            p["bd"].config(text=p["badge"], style=("warn" if p["badge"] != "●" else "bad") + ".Pill.TLabel", padding=(5, 0))
            p["bd"].pack(side="right", padx=(0, 8))
        else:
            p["bd"].pack_forget()

    def _schedule(self, e):
        """Lay out once the window stops changing size, not on every drag event."""
        if e.width != self._width:
            self._width = e.width
            if self._job:
                self.root.after_cancel(self._job)
            self._job = self.root.after(60 if self.compact is not None else 0, self._resize)

    def _resize(self):
        self._job = None
        width = self._width
        compact = self.root.winfo_width() < px(self.COMPACT)
        if compact != self.compact:
            self.compact = compact
            self.side.config(width=px(74 if compact else 220))
            for p in self.pages.values():
                if compact:
                    p["tx"].pack_forget()
                else:
                    p["tx"].pack(side="left", fill="x", expand=True, after=p["ic"])
            if compact:  # collapsed rail: navigation only, like Windows 11 apps
                self.logo.pack_forget()
                self.sub.pack_forget()
                self.nav.pack_configure(pady=(14, 0))
            else:
                self.logo.pack(anchor="w", padx=18, pady=(20, 2), before=self.nav)
                self.sub.pack(anchor="w", padx=21, pady=(0, 22), after=self.logo)
                self.nav.pack_configure(pady=0)
        self._head(width)
        for cb in self.on_resize:
            cb(width / px(1000) * 1000)  # layout thresholds are in 96-dpi pixels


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

    def __init__(self, parent, empty="Nenhuma mensagem ainda", bg=BG):
        import tkinter as tk
        from tkinter import ttk
        self.frame = ttk.Frame(parent, style="C.Soft.TFrame" if bg == CARD else "Soft.TFrame", padding=(4, 6))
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
        from tkinter import ttk
        box = tk.Frame(self.text, bg=SOFT)
        bub = ttk.Label(box, text=text, justify="left", wraplength=self._wrap(), style="Me.Bubble.TLabel" if mine else "Them.Bubble.TLabel")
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
    c = "C." if bg == CARD else ""
    row = tk.Frame(parent, bg=bg)
    row.pack(fill="x", pady=(10, 0))
    e = ttk.Entry(row, style=c + "TEntry")
    e.pack(side="left", fill="x", expand=True)
    e.bind("<Return>", lambda _: on_send())
    ttk.Button(row, text=label, style=c + "TButton", command=on_send).pack(side="left", padx=(8, 0), fill="y")
    return e


def when(iso):
    """'2026-12-10T15:03:00.000Z' -> '10/12 15:03' (local time)."""
    import datetime
    try:
        return datetime.datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone().strftime("%d/%m %H:%M")
    except (ValueError, AttributeError):
        return ""


def win11(w, border=None):
    """Windows 11 look through DWM: rounded corners, dark title bar in our colors, optional border color.
    Returns True when rounded corners took effect (Windows 11); silently does nothing elsewhere."""
    if sys.platform != "win32":
        return False
    import ctypes
    w.update_idletasks()
    h = ctypes.windll.user32.GetParent(w.winfo_id())

    def attr(n, color=None, value=None):
        v = int(color[5:7] + color[3:5] + color[1:3], 16) if color else value  # COLORREF is 0x00BBGGRR
        return ctypes.windll.dwmapi.DwmSetWindowAttribute(h, n, ctypes.byref(ctypes.c_int(v)), 4) == 0
    try:
        attr(20, value=1)  # dark mode frame
        attr(35, SIDE)  # title bar color
        attr(36, TXT)  # title text color
        if border:
            attr(34, border)
        return attr(33, value=2)  # DWMWCP_ROUND
    except Exception:  # no dwmapi / older Windows
        return False


def frameless(root, title):
    """Replace the Windows frame with our own: 1px neon border, title bar (drag, double-click to maximize, minimize,
    close) and a resize grip. Call while the window is withdrawn; returns the frame to build the window in."""
    import tkinter as tk
    win = sys.platform == "win32"
    root.overrideredirect(True)
    edge = tk.Frame(root, bg=LINE)
    edge.pack(fill="both", expand=True)
    bar = tk.Frame(edge, bg=SIDE, height=px(32))
    bar.pack(fill="x", padx=1, pady=(1, 0))
    bar.pack_propagate(False)
    body = tk.Frame(edge, bg=BG)
    body.pack(fill="both", expand=True, padx=1, pady=(0, 1))
    grab = [bar]
    try:
        root._mini = tk.PhotoImage(file=asset("icon.png")).subsample(16)
        grab.append(tk.Label(bar, image=root._mini, bg=SIDE))
        grab[-1].pack(side="left", padx=(10, 8))
    except tk.TclError:
        pass
    grab.append(tk.Label(bar, text=title.upper(), bg=SIDE, fg=MUTED, font=(FONT, 8, "bold")))
    grab[-1].pack(side="left")
    st = {"max": None}

    def hwnd():
        import ctypes
        return ctypes.windll.user32.GetParent(root.winfo_id())

    def work_area():
        if win:
            import win32api
            return win32api.GetMonitorInfo(win32api.MonitorFromWindow(hwnd(), 2))["Work"]  # 2: nearest monitor
        return 0, 0, root.winfo_screenwidth(), root.winfo_screenheight()

    def toggle():
        if st["max"]:
            root.geometry(st["max"])
            st["max"] = None
        else:
            st["max"] = root.geometry()
            l, t, r, b = work_area()
            root.geometry(f"{r - l}x{b - t}+{l}+{t}")
        mx.config(text=icon_char("restore" if st["max"] else "max"))

    def minimize():
        if win:
            import ctypes
            ctypes.windll.user32.ShowWindow(hwnd(), 6)  # SW_MINIMIZE; Tk refuses to iconify a frameless window
        else:
            root.overrideredirect(False)
            root.iconify()

    def close():
        cmd = root.protocol("WM_DELETE_WINDOW")
        root.tk.call(cmd) if cmd else root.destroy()

    def press(e):
        st["dx"], st["dy"] = e.x_root - root.winfo_x(), e.y_root - root.winfo_y()

    def drag(e):
        if st["max"]:  # dragging a maximized window restores it under the cursor
            size = st["max"].split("+")[0]
            st["dx"] = min(st["dx"], int(size.split("x")[0]) - px(140))
            st["max"] = None
            root.geometry(size)
            mx.config(text=icon_char("max"))
        root.geometry(f"+{e.x_root - st['dx']}+{max(e.y_root - st['dy'], work_area()[1])}")

    for w in grab:
        w.bind("<ButtonPress-1>", press)
        w.bind("<B1-Motion>", drag)
        w.bind("<Double-Button-1>", lambda e: toggle())

    def button(icon, command, hot):
        b = tk.Label(bar, text=icon_char(icon), bg=SIDE, fg=MUTED, font=icon_font(8), width=5)
        b.pack(side="right", fill="y")
        clickable((b,), command, lambda on: b.config(bg=hot if on else SIDE, fg="white" if on else MUTED))
        return b
    button("close", close, "#c42b1c")
    mx = button("max", toggle, HOVER)
    button("min", minimize, HOVER)

    grip = tk.Label(edge, text="◢", bg=BG, fg=LINE, font=(FONT, 8), cursor="bottom_right_corner", bd=0)
    grip.place(relx=1, rely=1, x=-1, y=-1, anchor="se")

    def grip_press(e):
        st["rs"] = (e.x_root, e.y_root, root.winfo_width(), root.winfo_height())

    def grip_drag(e):
        x, y, w, h = st["rs"]
        mw, mh = root.minsize()
        root.geometry(f"{max(mw, w + e.x_root - x)}x{max(mh, h + e.y_root - y)}")
    grip.bind("<ButtonPress-1>", grip_press)
    grip.bind("<B1-Motion>", grip_drag)

    # neon border while the window has focus: drawn by Windows 11 itself (rounded), else by our 1px frame
    focus = lambda on: win11(root, NEON if on else LINE) if st.get("dwm") else edge.config(bg=NEON if on else LINE)
    root.bind("<FocusIn>", lambda e: focus(True), add="+")
    root.bind("<FocusOut>", lambda e: focus(False), add="+")

    if win:
        def taskbar():  # frameless windows get no taskbar button / Alt+Tab entry until marked as an app window
            import ctypes
            u, h = ctypes.windll.user32, hwnd()
            u.SetWindowLongW(h, -20, (u.GetWindowLongW(h, -20) & ~0x80) | 0x40000)  # -TOOLWINDOW +APPWINDOW
            root.withdraw()
            root.after(10, root.deiconify)
            if win11(root, NEON):  # rounded corners: the square Tk border would be clipped, so Windows draws it
                st["dwm"] = True
                bar.pack_configure(padx=0, pady=0)
                body.pack_configure(padx=0, pady=0)
                grip.place_configure(x=-5, y=-5)
        root.after(50, taskbar)
    return body
