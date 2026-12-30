"""RemoteSup Admin: technician app — remote control, chat, file transfer and tickets."""
import base64
import io
import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import urllib.error
import urllib.request
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageTk

from common import (BAD, BG, CARD, CYAN, FONT, LINE, MUTED, OK, SIDE, TXT, WARN, ChatView, Link, Shell, StatusPill, app_dir, brand,
                    card, clickable, data_dir, entry_row, frameless, load_json, win11, pinned_cert, px, save_json, ssl_context, stat, stripe, update_exe,
                    when)

PREFS = os.path.join(data_dir(), "admin.json")
WHOAMI = 78
STATUS = {"aberto": "Aberto", "em_atendimento": "Em atendimento", "fechado": "Fechado"}
MAX_FILE = 50 * 1024 * 1024  # server accepts 60 MB per message; base64 adds ~33%

KEYMAP = {
    "Return": "enter", "BackSpace": "backspace", "Escape": "esc", "Tab": "tab", "Delete": "delete", "Insert": "insert",
    "Home": "home", "End": "end", "Prior": "pageup", "Next": "pagedown", "Up": "up", "Down": "down", "Left": "left",
    "Right": "right", "Control_L": "ctrlleft", "Control_R": "ctrlright", "Shift_L": "shiftleft", "Shift_R": "shiftright",
    "Alt_L": "altleft", "Alt_R": "altright", "Super_L": "winleft", "Super_R": "winright", "Win_L": "winleft",
    "Win_R": "winright", "Caps_Lock": "capslock", "space": "space", "App": "apps", "Menu": "apps", "Print": "printscreen",
}


def keyname(e):
    """Tk key event -> pyautogui key name (None if unmappable)."""
    if e.keysym in KEYMAP:
        return KEYMAP[e.keysym]
    if re.fullmatch(r"F\d{1,2}", e.keysym):
        return e.keysym.lower()
    if len(e.keysym) == 1:
        return e.keysym.lower()
    if e.char and len(e.char) == 1 and e.char.isprintable():
        return e.char
    return None


class Api:
    def __init__(self, server):
        self.server, self.token = server.rstrip("/"), None

    def __call__(self, path, method="GET", body=None):
        req = urllib.request.Request(self.server + "/api" + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.token}"})
        try:
            with urllib.request.urlopen(req, timeout=15, context=ssl_context()) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            raise RuntimeError(json.loads(e.read() or b"{}").get("error", str(e)))


def login_dialog(root):
    server = load_json(os.path.join(app_dir(), "config.json"), {}).get("server", "https://suporteinterno.updown.com.br:48080")
    prefs = load_json(PREFS, {"server": server, "username": ""})
    if prefs.get("token"):  # "manter conectado": reuse the saved login while the server still accepts it
        api = Api(prefs["server"])
        api.token = prefs["token"]
        try:
            return {"api": api, "admin": api("/me")}
        except Exception:
            pass
    win = tk.Toplevel(root)
    win.title("UpDown Suporte — Entrar")
    win11(win)
    win.resizable(False, False)
    win.configure(bg=BG)
    brand(win, "técnico")
    body = card(win, fill="both", expand=True, padx=20, pady=20)
    inner = ttk.Frame(body, style="Card.TFrame", padding=(26, 22))
    inner.pack(fill="both", expand=True)
    ttk.Label(inner, text="Entrar", style="Title.TLabel").pack(anchor="w")
    ttk.Label(inner, text="Use o mesmo login do painel de gerência.", style="CardMuted.TLabel").pack(anchor="w", pady=(2, 16))
    vals, result = {}, {}
    for k, label in (("username", "Usuário"), ("password", "Senha"), ("server", "Servidor")):
        ttk.Label(inner, text=label, style="Card.TLabel", font=(FONT, 9, "bold")).pack(anchor="w")
        vals[k] = ttk.Entry(inner, width=38, show="•" if k == "password" else "", style="C.TEntry")
        vals[k].insert(0, prefs.get(k, ""))
        vals[k].pack(fill="x", pady=(3, 12))
    keep = tk.BooleanVar(value=True)
    ttk.Checkbutton(inner, text="Manter conectado", variable=keep, style="Card.TCheckbutton").pack(anchor="w")
    err = ttk.Label(inner, text="", style="Card.TLabel", foreground=BAD, wraplength=300)
    err.pack(anchor="w", pady=(8, 0))
    btn = ttk.Button(inner, text="Entrar", style="C.TButton")
    btn.pack(fill="x", pady=(8, 0))

    def go(_=None):
        err.config(text="")
        btn.config(text="Entrando…", state="disabled")
        win.update_idletasks()
        api = Api(vals["server"].get())
        try:
            r = api("/login", "POST", {"username": vals["username"].get(), "password": vals["password"].get(), "remember": keep.get()})
        except Exception as e:
            btn.config(text="Entrar", state="normal")
            msg = str(getattr(e, "reason", e)) if not isinstance(e, RuntimeError) else str(e)
            if "CERTIFICATE_VERIFY_FAILED" in msg:
                msg = ("O certificado do servidor não confere com o config.json desta pasta. Baixe o config.json "
                       "novo no painel (Implantação) e coloque ao lado do app (apague server.cer antigo, se houver).")
            return err.config(text=msg)
        api.token = r["token"]
        save_json(PREFS, {"server": api.server, "username": vals["username"].get(), "token": api.token if keep.get() else None})
        result.update(api=api, admin=r["admin"])
        win.destroy()

    btn.config(command=go)
    win.bind("<Return>", go)
    win.protocol("WM_DELETE_WINDOW", root.destroy)
    (vals["password"] if prefs.get("username") else vals["username"]).focus()
    root.wait_window(win)
    return result


def trust_cert_for_browser():
    """Once per PC: add the server certificate to the user's trusted roots so Edge/Chrome open the panel without a warning.
    Windows shows its own confirmation dialog; nothing happens if the user declines."""
    prefs, cert = load_json(PREFS, {}), pinned_cert()
    if sys.platform != "win32" or not cert or prefs.get("certTrusted") == cert.decode(errors="ignore"):
        return
    path = os.path.join(tempfile.gettempdir(), "updown-suporte.cer")
    with open(path, "wb") as f:
        f.write(cert)
    ok = subprocess.run(["certutil", "-user", "-addstore", "Root", path], capture_output=True, creationflags=0x08000000).returncode == 0
    if ok:
        prefs["certTrusted"] = cert.decode(errors="ignore")
        save_json(PREFS, prefs)


def tool(parent, text, command, side="left", danger=False):
    """Rounded button for the dark viewer toolbar."""
    b = ttk.Button(parent, text=text, command=command, style="S.Danger.TButton" if danger else "S.Ghost.TButton")
    b.pack(side=side, padx=3, pady=6)
    return b


class Viewer:
    """Remote screen window for one machine."""

    def __init__(self, app, mid):
        self.app, self.mid, self.photo, self.box, self.last_move = app, mid, None, None, 0
        self.win = tk.Toplevel(app.root)
        self.win.title(f"{app.mname(mid)} — Acesso remoto")
        self.win.geometry("1280x800")
        win11(self.win)
        self.win.configure(bg="#05041a")
        bar = tk.Frame(self.win, bg=SIDE)
        bar.pack(fill="x")
        tk.Frame(self.win, bg=LINE, height=1).pack(fill="x")
        tk.Label(bar, text=app.mname(mid), bg=SIDE, fg="white", font=(FONT, 11, "bold")).pack(side="left", padx=(14, 12), pady=6)
        tool(bar, "Enviar arquivo", lambda: app.send_file(mid))
        tool(bar, "Chat", lambda: app.open_chat(mid))
        self.fs = tool(bar, "Tela cheia", self.fullscreen)
        self.keep = tk.BooleanVar(value=True)
        tk.Checkbutton(bar, text="Manter conectado", variable=self.keep, bg=SIDE, fg="#cfc8f5", selectcolor=SIDE, activebackground=SIDE,
                       activeforeground="white", bd=0, highlightthickness=0, font=(FONT, 9)).pack(side="left", padx=10)
        tool(bar, "Encerrar", self.close, side="right", danger=True)
        self.waiting = False
        self.info = tk.Label(bar, text="Aguardando imagem…", bg=SIDE, fg=CYAN, font=(FONT, 9))
        self.info.pack(side="right", padx=12)
        self.screen = tk.Label(self.win, bg="#05041a", takefocus=1, fg="#8f88c4", font=(FONT, 12), text="Conectando à máquina…")
        self.screen.pack(fill="both", expand=True)
        s = self.screen
        s.bind("<Motion>", lambda e: self.mouse(e, "move"))
        for n, b in ((1, "left"), (2, "middle"), (3, "right")):
            s.bind(f"<ButtonPress-{n}>", lambda e, b=b: (s.focus_set(), self.mouse(e, "down", b)))
            s.bind(f"<ButtonRelease-{n}>", lambda e, b=b: self.mouse(e, "up", b))
        s.bind("<MouseWheel>", lambda e: self.send({"kind": "wheel", "delta": e.delta}))
        s.bind("<KeyPress>", lambda e: self.key(e, "keydown"))
        s.bind("<KeyRelease>", lambda e: self.key(e, "keyup"))
        s.bind("<FocusOut>", lambda e: self.release())  # Alt+Tab etc.: the key-ups would go to another window
        self.down = {}  # keycode -> name sent on key-down, so the key-up releases the very same key
        self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.start()
        s.focus_set()

    def fullscreen(self):
        full = not self.win.attributes("-fullscreen")
        self.win.attributes("-fullscreen", full)
        self.fs.config(text="Sair da tela cheia" if full else "Tela cheia")

    def start(self):
        self.waiting = self.live = False
        self.app.link.send({"type": "session_start", "machineId": self.mid, "acks": True})

    def ended(self, m):
        if self.keep.get() and not m.get("final"):  # never retry when the user ended it or another tech holds it
            self.waiting, self.live = True, False  # App retries when the machine shows up online again
            self.info.config(text=f"{m.get('reason', '')} — aguardando a máquina voltar para reconectar…", fg="#ffd27a")
        else:
            self.close(notify=False)
            messagebox.showinfo("Sessão encerrada", f"{self.app.mname(self.mid)}: {m.get('reason', '')}")

    def send(self, m):
        self.app.link.send({"type": "input", "machineId": self.mid, **m})

    def release(self):
        if self.down:
            self.down.clear()
            self.send({"kind": "release"})

    def mouse(self, e, kind, button="left"):
        if not self.box:
            return
        if kind == "move" and time.time() - self.last_move < 0.04:  # throttle moves to ~25/s
            return
        self.last_move = time.time()
        ox, oy, w, h = self.box
        x, y = min(max((e.x - ox) / w, 0), 1), min(max((e.y - oy) / h, 0), 1)
        self.send({"kind": kind, "x": x, "y": y, "button": button})

    def key(self, e, kind):
        # key-up may map differently (Shift released first, or e.char empty on release): reuse the key-down name
        k = keyname(e) if kind == "keydown" else self.down.pop(e.keycode, None) or keyname(e)
        if k:
            if kind == "keydown":
                self.down[e.keycode] = k
            self.send({"kind": kind, "key": k})
        return "break"  # keep Tab/Alt etc. from acting on this window

    def frame(self, data):
        if self.waiting:  # stray frame from the session that just dropped
            return
        im = Image.open(io.BytesIO(base64.b64decode(data)))
        W, H = max(self.screen.winfo_width(), 1), max(self.screen.winfo_height(), 1)
        scale = min(W / im.width, H / im.height)
        w, h = max(int(im.width * scale), 1), max(int(im.height * scale), 1)
        self.box = ((W - w) / 2, (H - h) / 2, w, h)  # image is centered in the label
        im.draft("RGB", (w, h))  # JPEG decodes straight at 1/2, 1/4.. size when shrinking: much less CPU and memory
        im = im if im.size == (w, h) else im.resize((w, h), Image.BILINEAR)
        if self.photo and self.photo.width() == w and self.photo.height() == h:
            self.photo.paste(im)  # reuse the Tk image instead of allocating one per frame
        else:
            self.photo = ImageTk.PhotoImage(im)
            self.screen.config(image=self.photo)
        if not self.live:
            self.live = True
            self.info.config(text="● Conectado — clique na tela para usar o teclado", fg=CYAN)

    def close(self, notify=True):
        if notify:
            self.app.link.send({"type": "session_stop", "machineId": self.mid})
        self.app.viewers.pop(self.mid, None)
        self.win.destroy()


class ChatWin:
    def __init__(self, app, mid):
        self.app, self.mid = app, mid
        self.win = tk.Toplevel(app.root)
        self.win.title(f"Chat — {app.mname(mid)}")
        self.win.geometry(f"{px(420)}x{px(560)}")
        win11(self.win)
        self.win.configure(bg=BG)
        body = ttk.Frame(self.win, padding=16)
        body.pack(fill="both", expand=True)
        m = next((x for x in app.machines if x["id"] == mid), {})
        ttk.Label(body, text=app.mname(mid), font=(FONT, 13, "bold")).pack(anchor="w")
        ttk.Label(body, text=(m.get("user") or {}).get("name", "sem usuário vinculado"), style="Muted.TLabel").pack(anchor="w", pady=(0, 10))
        self.view = ChatView(body, "Nenhuma mensagem ainda.")
        self.view.pack(fill="both", expand=True)
        self.entry = entry_row(body, self.send)
        self.win.protocol("WM_DELETE_WINDOW", lambda: (app.chats.pop(mid, None), self.win.destroy()))
        for c in app.api(f"/machines/{mid}/chat"):
            self.add(c)
        self.entry.focus_set()

    def add(self, c):
        self.view.add(c["from"], c["text"], when(c.get("at")), "me" if c.get("side") == "admin" else "them")

    def send(self):
        text = self.entry.get().strip()
        if text and self.app.link.send({"type": "chat", "machineId": self.mid, "text": text}):
            self.entry.delete(0, "end")


def admin_initials(name):
    return "".join(w[0] for w in name.split()[:2]).upper()


TFILTERS = {"Em aberto": lambda t, me: t["status"] != "fechado", "Meus": lambda t, me: t.get("assignedTo") == me and t["status"] != "fechado",
            "Aguardando": lambda t, me: t["status"] == "aberto", "Fechados": lambda t, me: t["status"] == "fechado", "Todos": lambda t, me: True}


class App:
    def __init__(self, root, api, admin):
        self.root, self.api, self.admin = root, api, admin
        self.machines, self.tickets, self.admins = [], [], []
        self.viewers, self.chats, self.q, self._shown = {}, {}, queue.Queue(), None
        self._loading, self._again, self._seen, self._focus, self._lay = False, False, None, None, None
        root.title(f"UpDown Suporte — {admin['name']}")
        body = frameless(root, f"UpDown Suporte  ·  {admin['name']}")
        w, h = px(660), px(560)
        root.geometry(f"{w}x{h}+{(root.winfo_screenwidth() - w) // 2}+{(root.winfo_screenheight() - h) // 3}")
        root.minsize(px(600), px(480))
        root.deiconify()
        sh = self.shell = Shell(body, "técnico")
        self.pill = StatusPill(sh.footer, bg=SIDE, side="top", anchor="w")
        self.pill.set("Conectando…", "warn")
        self.who = tk.Label(sh.footer, text=admin["name"], bg=SIDE, fg=TXT, font=(FONT, 10, "bold"), anchor="w")
        self.who.pack(fill="x", pady=(10, 0))
        out = tk.Label(sh.footer, text="Sair", bg=SIDE, fg=MUTED, font=(FONT, 9), anchor="w")
        out.pack(fill="x")
        clickable((out,), self.logout, lambda on: out.config(fg="#ff8a8a" if on else MUTED))
        self.status = tk.Label(sh.content, text="", bg=BG, fg=MUTED, font=(FONT, 9), anchor="w")
        self.status.pack(side="bottom", fill="x", pady=(8, 0))

        # --- machines ---
        mf, acts = sh.page("machines", "Máquinas", "pc", "Duplo clique (ou Enter) numa máquina online para acessar.")
        ttk.Button(acts, text="Conectar", style="Accent.TButton", command=self.connect).pack(side="right")
        ttk.Button(acts, text="Enviar arquivo", style="Ghost.TButton", command=lambda: self.send_file(self.sel_machine())).pack(side="right", padx=8)
        ttk.Button(acts, text="Chat", style="Ghost.TButton", command=lambda: self.open_chat(self.sel_machine())).pack(side="right")
        stats = tk.Frame(mf, bg=BG)
        stats.pack(fill="x", pady=(0, 14))
        self.stats, self.stat_boxes = {}, []
        for i, (k, label, color) in enumerate((("on", "Online", OK), ("off", "Offline", MUTED), ("live", "Em sessão", CYAN), ("wait", "Chamados aguardando", WARN))):
            box, self.stats[k] = stat(stats, label, color, "Chamados" if k == "wait" else None)
            self.stat_boxes.append(box)
            box.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 12, 0))
            stats.columnconfigure(i, weight=1, uniform="s")
        top = tk.Frame(mf, bg=BG)
        top.pack(fill="x", pady=(0, 10))
        self.mq = tk.StringVar()
        self.mq.trace_add("write", lambda *_: self.render())
        search = ttk.Entry(top, textvariable=self.mq)
        search.pack(side="left", fill="x", expand=True)
        self.mfilter = ttk.Combobox(top, values=("Todas", "Online", "Offline"), state="readonly", width=10)
        self.mfilter.set("Todas")
        self.mfilter.bind("<<ComboboxSelected>>", lambda e: self.render())
        self.mfilter.pack(side="left", padx=(8, 0))
        tk.Label(top, text="Buscar", bg=BG, fg=MUTED, font=(FONT, 9)).pack(side="left", padx=(0, 8), before=search)
        cols = ("nome", "usuario", "status", "so", "ip")
        mbox = card(mf, fill="both", expand=True)
        self.mtree = ttk.Treeview(mbox, columns=cols, show="headings", selectmode="browse")
        for c, t, w in zip(cols, ("Máquina", "Usuário", "Status", "Sistema", "IP local"), (200, 180, 140, 280, 130)):
            self.mtree.heading(c, text=t, anchor="w")
            self.mtree.column(c, width=w, minwidth=80, anchor="w")
        self.mtree.pack(fill="both", expand=True)
        self.mtree.bind("<Double-1>", lambda e: self.connect())
        self.mtree.bind("<Return>", lambda e: self.connect())

        # --- tickets ---
        tf, _ = sh.page("tickets", "Chamados", "ticket", "Atenda, responda e feche os chamados dos usuários.")
        self.t_left = left = tk.Frame(tf, bg=BG)
        self.t_right = right = card(tf)
        right.outer.pack_forget()
        lt = tk.Frame(left, bg=BG)
        lt.pack(fill="x", pady=(0, 10))
        tk.Label(lt, text="Mostrar", bg=BG, fg=MUTED, font=(FONT, 9)).pack(side="left", padx=(0, 8))
        self.tfilter = ttk.Combobox(lt, values=tuple(TFILTERS), state="readonly", width=14)
        self.tfilter.set("Em aberto")
        self.tfilter.bind("<<ComboboxSelected>>", lambda e: self.render())
        self.tfilter.pack(side="left")
        cols = ("num", "titulo", "status")
        tbox = card(left, fill="both", expand=True)
        self.ttree = ttk.Treeview(tbox, columns=cols, show="headings", selectmode="browse", height=6)
        for c, t, w, st in zip(cols, ("#", "Assunto", "Status"), (54, 190, 130), (False, True, False)):
            self.ttree.heading(c, text=t, anchor="w")
            self.ttree.column(c, width=w, minwidth=50, anchor="w", stretch=st)
        self.ttree.pack(fill="both", expand=True)
        self.ttree.bind("<<TreeviewSelect>>", lambda e: self.show_ticket())
        self.ttree.bind("<ButtonRelease-1>", lambda e: self.ttree.identify_row(e.y) and self.open_detail(True))
        self.ttree.bind("<Return>", lambda e: self.open_detail(True))
        inner = tk.Frame(right, bg=CARD)
        inner.pack(fill="both", expand=True, padx=16, pady=14)
        self.t_back = ttk.Button(inner, text="‹  Chamados", style="C.Ghost.TButton", command=lambda: self.open_detail(False))
        self.t_title = ttk.Label(inner, text="Selecione um chamado", style="H.TLabel")
        self.t_title.pack(anchor="w")
        self.t_meta = ttk.Label(inner, text="", style="CardMuted.TLabel")
        self.t_meta.pack(anchor="w", pady=(2, 10))
        inner.bind("<Configure>", lambda e: (self.t_title.config(wraplength=e.width), self.t_meta.config(wraplength=e.width)))
        acts = tk.Frame(inner, bg=CARD)
        acts.pack(fill="x", pady=(0, 12))
        ttk.Button(acts, text="Assumir", style="C.Accent.TButton", command=lambda: self.ticket_update(assignedTo=admin["id"], status="em_atendimento")).pack(side="left")
        ttk.Button(acts, text="Acessar máquina", style="C.Ghost.TButton", command=lambda: self.connect(self.sel_ticket() and self.sel_ticket()["machineId"])).pack(side="left", padx=8)
        self.btn_close = ttk.Button(acts, text="Fechar chamado", style="C.Danger.TButton", command=self.toggle_ticket)
        self.btn_close.pack(side="right")
        self.tview = ChatView(inner, "As mensagens do chamado aparecem aqui.", bg=CARD)
        self.tview.pack(fill="both", expand=True)
        self.t_in = entry_row(inner, self.reply, "Responder", bg=CARD)
        self.t_in.master.pack(side="bottom", before=self.tview.frame)  # small window: the conversation shrinks, never the reply box
        self.layout, self.wide, self.detail = None, True, False
        sh.on_resize.append(self.relayout)
        sh.select("machines")

        self.link = Link(api.server, lambda: {"type": "hello", "role": "admin", "token": api.token}, self.q.put)
        self.refresh()
        root.after(30, self.pump)

    def relayout(self, width):
        """Hide minor columns and stack the ticket list over the conversation when the window is narrow."""
        small = self.shell.compact
        cols = 4 if width >= 470 else 2  # metric cards: one row, or 2x2 when very narrow
        ncol = 5 if width >= 900 else 4 if width >= 700 else 3
        if (small, cols, ncol) == self._lay:
            return self._stack(width >= 880)
        self._lay = (small, cols, ncol)
        self.pill.compact(small)
        for b in self.stat_boxes:
            b.compact(width < 900)
        self.who.config(text=admin_initials(self.admin["name"]) if small else self.admin["name"])
        self.mtree.configure(displaycolumns=("nome", "usuario", "status", "so", "ip")[:ncol])
        for i, b in enumerate(self.stat_boxes):
            b.grid(row=i // cols, column=i % cols, padx=(0 if i % cols == 0 else 12, 0), pady=(0, 0 if cols == 4 else 12))
        b.master.columnconfigure((2, 3), weight=1 if cols == 4 else 0, uniform="s" if cols == 4 else "")
        self._stack(width >= 880)

    def open_detail(self, on):
        """Narrow window works like a phone: the ticket list, or one ticket full screen with a back button."""
        self.detail = on and bool(self.sel_ticket())
        self._stack(self.wide)

    def _stack(self, wide):
        self.wide = wide
        key = (wide, self.detail and not wide)
        if key == self.layout:
            return
        self.layout = key
        self.t_left.pack_forget()
        self.t_right.outer.pack_forget()
        self.t_back.pack_forget()
        if wide:
            self.t_left.pack(side="left", fill="both", padx=(0, 16))
            self.t_right.outer.pack(side="left", fill="both", expand=True)
        elif self.detail:
            self.t_back.pack(anchor="w", pady=(0, 10), before=self.t_title)
            self.t_right.outer.pack(fill="both", expand=True)
        else:
            self.t_left.pack(fill="both", expand=True)

    def logout(self):
        try:
            self.api("/logout", "POST", {})
        except Exception:
            pass
        prefs = load_json(PREFS, {})
        prefs.pop("token", None)
        save_json(PREFS, prefs)
        self.root.destroy()

    # ---- data ----
    def refresh(self):
        """Load in a worker thread so the window never waits on the network; a burst of refreshes becomes one more load."""
        if self._loading:
            self._again = True
            return
        self._loading, self._again = True, False
        threading.Thread(target=self._fetch, daemon=True).start()

    def _fetch(self):
        try:
            self.q.put({"type": "_data", "data": (self.api("/machines"), self.api("/tickets"), self.api("/admins"))})
        except Exception as e:
            self.q.put({"type": "_data", "error": str(e)})

    def loaded(self, m):
        self._loading = False
        if self._again:
            self.refresh()
        if "error" in m:
            return self.status.config(text=f"Erro ao carregar dados: {m['error']}")
        if self.status.cget("text").startswith("Erro ao carregar"):
            self.status.config(text="")
        seen = json.dumps(m["data"], sort_keys=True)
        if seen != self._seen:  # most refresh events change nothing we show: skip rebuilding the lists
            self._seen = seen
            self.machines, self.tickets, self.admins = m["data"]
            self.render()
        online = {x["id"] for x in self.machines if x["online"]}
        for v in list(self.viewers.values()):
            if v.waiting and v.mid in online:
                v.start()
        tid, self._focus = self._focus, None
        if tid and self.ttree.exists(tid):
            self.shell.select("tickets")
            self.ttree.selection_set(tid)
            self.ttree.see(tid)
            self.root.after_idle(lambda: self.open_detail(True))

    def mname(self, mid):
        m = next((x for x in self.machines if x["id"] == mid), None)
        return (m.get("alias") or m.get("info", {}).get("hostname") or mid) if m else mid

    def render(self):
        sel_m, sel_t = self.mtree.selection(), self.ttree.selection()
        q, f = self.mq.get().lower(), self.mfilter.get()
        self.mtree.delete(*self.mtree.get_children())
        for m in sorted(self.machines, key=lambda m: (not m["online"], self.mname(m["id"]).lower())):
            i, user = m.get("info", {}), (m.get("user") or {}).get("name", "—")
            if (f == "Online" and not m["online"]) or (f == "Offline" and m["online"]):
                continue
            if q and not any(q in str(v).lower() for v in (self.mname(m["id"]), user, i.get("localIp"), m.get("ip"), i.get("winUser"))):
                continue
            st = "● Em sessão" if m.get("inSession") else "● Online" if m["online"] else "○ Offline"
            self.mtree.insert("", "end", iid=m["id"], values=(self.mname(m["id"]), user, st, i.get("os", ""), i.get("localIp", "")),
                              tags=() if m["online"] else ("off",))
        stripe(self.mtree)
        online = sum(m["online"] for m in self.machines)
        self.stats["on"](online)
        self.stats["off"](len(self.machines) - online)
        self.stats["live"](sum(bool(m.get("inSession")) for m in self.machines))
        self.shell.set_subtitle("machines", f"{online} de {len(self.machines)} online · duplo clique (ou Enter) numa máquina online para acessar.")

        admins = {a["id"]: a["name"] for a in self.admins}
        self.admin_names = admins
        flt = TFILTERS[self.tfilter.get()]
        self.ttree.delete(*self.ttree.get_children())
        for t in sorted(self.tickets, key=lambda t: t["updatedAt"], reverse=True):
            if flt(t, self.admin["id"]):
                self.ttree.insert("", "end", iid=t["id"], values=(t["number"], t["title"], STATUS.get(t["status"])), tags=(t["status"],))
        stripe(self.ttree)
        n_open = sum(t["status"] == "aberto" for t in self.tickets)
        self.stats["wait"](n_open)
        self.shell.badge("tickets", n_open or "")
        for tree, sel in ((self.mtree, sel_m), (self.ttree, sel_t)):
            keep = [s for s in sel if tree.exists(s)]
            if keep:
                tree.selection_set(keep)
        self.show_ticket()

    def sel_machine(self):
        s = self.mtree.selection()
        return s[0] if s else None

    def sel_ticket(self):
        s = self.ttree.selection()
        return next((t for t in self.tickets if s and t["id"] == s[0]), None)

    # ---- actions ----
    def connect(self, mid=None):
        mid = mid or self.sel_machine()
        if not mid:
            return self.status.config(text="Selecione uma máquina.")
        if mid in self.viewers:
            return self.viewers[mid].win.lift()
        self.viewers[mid] = Viewer(self, mid)

    def open_chat(self, mid):
        if not mid:
            return self.status.config(text="Selecione uma máquina.")
        if mid in self.chats:
            return self.chats[mid].win.lift()
        self.chats[mid] = ChatWin(self, mid)

    def send_file(self, mid):
        if not mid:
            return self.status.config(text="Selecione uma máquina.")
        path = filedialog.askopenfilename(title="Arquivo para enviar")
        if not path:
            return
        if os.path.getsize(path) > MAX_FILE:
            return messagebox.showerror("Arquivo", "Limite de 50 MB por arquivo.")
        with open(path, "rb") as f:
            data = base64.b64encode(f.read()).decode()
        ok = self.link.send({"type": "file", "machineId": mid, "name": os.path.basename(path), "data": data})
        self.status.config(text=f"{os.path.basename(path)} enviado para Downloads\\UpDownSuporte de {self.mname(mid)}." if ok else "Sem conexão com o servidor.")

    def ticket_update(self, **body):
        t = self.sel_ticket()
        if not t:
            return self.status.config(text="Selecione um chamado.")
        try:
            self.api(f"/tickets/{t['id']}", "PUT", body)
        except Exception as e:
            messagebox.showerror("Chamado", str(e))
        self.refresh()

    def toggle_ticket(self):
        t = self.sel_ticket()
        self.ticket_update(status="em_atendimento" if t and t["status"] == "fechado" else "fechado")

    def show_ticket(self):
        t = self.sel_ticket()
        if t:
            user = next(((m.get("user") or {}).get("name") for m in self.machines if m["id"] == t["machineId"]), None) or "—"
            self.t_title.config(text=f"#{t['number']}  {t['title']}")
            self.t_meta.config(text=f"{STATUS.get(t['status'])} · {user} · {self.mname(t['machineId'])} · responsável: "
                                    f"{self.admin_names.get(t.get('assignedTo'), 'ninguém')}")
            self.btn_close.config(text="Reabrir" if t["status"] == "fechado" else "Fechar chamado")
        else:
            self.t_title.config(text="Selecione um chamado")
            self.t_meta.config(text="")
        shown = (t["id"], len(t["messages"])) if t else None
        if shown == self._shown:
            return  # nothing new; keep the scroll position
        self._shown = shown
        self.tview.clear()
        for m in t["messages"] if t else []:
            self.tview.add(m["from"], m["text"], when(m.get("at")), "me" if m["side"] == "admin" else "them")

    def reply(self):
        t, text = self.sel_ticket(), self.t_in.get().strip()
        if t and text and self.link.send({"type": "ticket_reply", "ticketId": t["id"], "text": text}):
            self.t_in.delete(0, "end")

    # ---- server events ----
    def pump(self):
        frames = {}
        while not self.q.empty():
            m = self.q.get()
            if m.get("type") == "frame":
                frames[m["machineId"]] = m["data"]  # only draw the newest frame per machine
            else:
                self.handle(m)
        for mid, data in frames.items():
            if mid in self.viewers:
                self.viewers[mid].frame(data)
                self.link.send({"type": "frame_ack", "machineId": mid})  # agent sends the next frame only now
        self.root.after(30, self.pump)

    def auto_update(self, sha):
        try:
            if update_exe(self.api.server, "admin", sha, WHOAMI):
                self.q.put({"type": "_updated"})
        except Exception as e:  # e.g. no write permission in Program Files
            self.q.put({"type": "_update_failed", "error": str(e)})

    def handle(self, m):
        t = m.get("type")
        if t == "_connected":
            self.pill.set("Conectado", "ok")
            for v in self.viewers.values():  # resume remote sessions after our own link dropped
                v.start()
        elif t == "_disconnected":
            self.pill.set("Sem conexão", "bad")
        elif t == "update":
            threading.Thread(target=self.auto_update, args=(m["sha256"],), daemon=True).start()
        elif t == "_updated":
            if messagebox.askyesno("Atualização", "Nova versão do app instalada.\n\nReiniciar agora? (acessos remotos abertos serão fechados)"):
                # without the reset, PyInstaller makes the new app share this one's temp folder, deleted when we exit
                subprocess.Popen([sys.executable], env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"})
                self.root.destroy()
        elif t == "_update_failed":
            self.status.config(text="Falha ao atualizar o app: " + m["error"])
        elif t == "error":
            messagebox.showerror("Servidor", m.get("error", "") + "\nFaça login novamente.")
            self.root.destroy()
        elif t == "refresh":
            self.refresh()
        elif t == "_data":
            self.loaded(m)
        elif t == "chat":
            if m["machineId"] not in self.chats and m.get("side") == "user":
                self.open_chat(m["machineId"])  # history load already includes this message
                self.root.bell()
            elif m["machineId"] in self.chats:
                self.chats[m["machineId"]].add(m)
        elif t == "session_end":
            v = self.viewers.get(m["machineId"])
            if v:
                v.ended(m)
        elif t == "dispatch":
            self._focus = m.get("ticketId")  # selected once the reload that brings the ticket lands
            self.refresh()
            self.root.deiconify()
            self.root.lift()
            self.root.bell()
            if messagebox.askyesno("Atendimento direcionado", f"{m.get('by')} direcionou {self.mname(m['machineId'])} para você.\n\nConectar agora?"):
                self.connect(m["machineId"])


if __name__ == "__main__":
    if sys.argv[1:] == ["--whoami"]:  # auto-update checks a downloaded build is really this app before installing it
        sys.exit(WHOAMI)
    root = tk.Tk()
    root.withdraw()
    r = login_dialog(root)
    if r:
        trust_cert_for_browser()
        App(root, r["api"], r["admin"])
        root.mainloop()
