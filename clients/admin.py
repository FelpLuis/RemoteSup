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

from common import BG, CYAN, NAVY, Link, app_dir, brand, data_dir, load_json, pinned_cert, save_json, ssl_context, update_exe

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
    server = load_json(os.path.join(app_dir(), "config.json"), {}).get("server", "https://190.111.110.13:48080")
    prefs = load_json(PREFS, {"server": server, "username": ""})
    if prefs.get("token"):  # "manter conectado": reuse the saved login while the server still accepts it
        api = Api(prefs["server"])
        api.token = prefs["token"]
        try:
            return {"api": api, "admin": api("/me")}
        except Exception:
            pass
    win = tk.Toplevel(root)
    win.title("UpDown Suporte — Login")
    win.resizable(False, False)
    win.configure(bg=BG)
    head = tk.Frame(win)
    head.grid(row=0, column=0, columnspan=2, sticky="ew")
    brand(head, "técnico")
    vals, result = {}, {}
    for i, (k, label) in enumerate((("server", "Servidor"), ("username", "Usuário"), ("password", "Senha"))):
        ttk.Label(win, text=label).grid(row=i + 1, column=0, sticky="w", padx=8, pady=4)
        vals[k] = ttk.Entry(win, width=34, show="*" if k == "password" else "")
        vals[k].insert(0, prefs.get(k, ""))
        vals[k].grid(row=i + 1, column=1, padx=8, pady=4)
    keep = tk.BooleanVar(value=True)
    ttk.Checkbutton(win, text="Manter conectado", variable=keep).grid(row=4, column=1, sticky="w", padx=8)

    def go(_=None):
        api = Api(vals["server"].get())
        try:
            r = api("/login", "POST", {"username": vals["username"].get(), "password": vals["password"].get(), "remember": keep.get()})
        except Exception as e:
            return messagebox.showerror("Login", str(e), parent=win)
        api.token = r["token"]
        save_json(PREFS, {"server": api.server, "username": vals["username"].get(), "token": api.token if keep.get() else None})
        result.update(api=api, admin=r["admin"])
        win.destroy()

    ttk.Button(win, text="Entrar", command=go).grid(row=5, column=1, sticky="e", padx=8, pady=8)
    win.bind("<Return>", go)
    win.protocol("WM_DELETE_WINDOW", root.destroy)
    vals["password"].focus()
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


class Viewer:
    """Remote screen window for one machine."""

    def __init__(self, app, mid):
        self.app, self.mid, self.photo, self.box, self.last_move = app, mid, None, None, 0
        self.win = tk.Toplevel(app.root)
        self.win.title(f"Acesso remoto — {app.mname(mid)}")
        self.win.geometry("1280x800")
        bar = ttk.Frame(self.win)
        bar.pack(fill="x")
        ttk.Button(bar, text="Enviar arquivo", command=lambda: app.send_file(mid)).pack(side="left", padx=2, pady=2)
        ttk.Button(bar, text="Chat", command=lambda: app.open_chat(mid)).pack(side="left", padx=2)
        ttk.Button(bar, text="Encerrar", command=self.close).pack(side="left", padx=2)
        self.keep = tk.BooleanVar(value=True)
        ttk.Checkbutton(bar, text="Manter conectado (reconecta após queda ou reinício)", variable=self.keep).pack(side="left", padx=8)
        self.waiting = False
        self.info = ttk.Label(bar, text="Aguardando imagem…")
        self.info.pack(side="left", padx=10)
        self.screen = tk.Label(self.win, bg="black", takefocus=1)
        self.screen.pack(fill="both", expand=True)
        s = self.screen
        s.bind("<Motion>", lambda e: self.mouse(e, "move"))
        for n, b in ((1, "left"), (2, "middle"), (3, "right")):
            s.bind(f"<ButtonPress-{n}>", lambda e, b=b: (s.focus_set(), self.mouse(e, "down", b)))
            s.bind(f"<ButtonRelease-{n}>", lambda e, b=b: self.mouse(e, "up", b))
        s.bind("<MouseWheel>", lambda e: self.send({"kind": "wheel", "delta": e.delta}))
        s.bind("<KeyPress>", lambda e: self.key(e, "keydown"))
        s.bind("<KeyRelease>", lambda e: self.key(e, "keyup"))
        self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.start()
        s.focus_set()

    def start(self):
        self.waiting = False
        self.app.link.send({"type": "session_start", "machineId": self.mid})

    def ended(self, m):
        if self.keep.get() and not m.get("final"):  # never retry when the user ended it or another tech holds it
            self.waiting = True  # App retries when the machine shows up online again
            self.info.config(text=f"{m.get('reason', '')} — aguardando a máquina voltar para reconectar…")
        else:
            self.close(notify=False)
            messagebox.showinfo("Sessão encerrada", f"{self.app.mname(self.mid)}: {m.get('reason', '')}")

    def send(self, m):
        self.app.link.send({"type": "input", "machineId": self.mid, **m})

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
        k = keyname(e)
        if k:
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
        self.photo = ImageTk.PhotoImage(im.resize((w, h), Image.BILINEAR))
        self.screen.config(image=self.photo)
        self.info.config(text="Conectado — clique na tela para controlar o teclado")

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
        self.win.geometry("420x420")
        self.box = tk.Text(self.win, state="disabled", wrap="word", relief="flat", padx=8, pady=6)
        self.box.pack(fill="both", expand=True)
        row = ttk.Frame(self.win)
        row.pack(fill="x")
        self.entry = ttk.Entry(row)
        self.entry.pack(side="left", fill="x", expand=True, padx=4, pady=4)
        self.entry.bind("<Return>", lambda e: self.send())
        ttk.Button(row, text="Enviar", command=self.send).pack(side="left", padx=4)
        self.win.protocol("WM_DELETE_WINDOW", lambda: (app.chats.pop(mid, None), self.win.destroy()))
        for c in app.api(f"/machines/{mid}/chat"):
            self.add(c)

    def add(self, c):
        self.box.config(state="normal")
        self.box.insert("end", f"{c['from']}: {c['text']}\n")
        self.box.see("end")
        self.box.config(state="disabled")

    def send(self):
        text = self.entry.get().strip()
        if text and self.app.link.send({"type": "chat", "machineId": self.mid, "text": text}):
            self.entry.delete(0, "end")


class App:
    def __init__(self, root, api, admin):
        self.root, self.api, self.admin = root, api, admin
        self.machines, self.tickets, self.admins = [], [], []
        self.viewers, self.chats, self.q = {}, {}, queue.Queue()
        root.deiconify()
        root.title(f"UpDown Suporte — {admin['name']}")
        root.geometry("1000x660")
        bar = brand(root, f"técnico · {admin['name']}")
        tk.Button(bar, text="Sair", command=self.logout, bg=NAVY, fg=CYAN, bd=0, activebackground=NAVY).pack(side="right", padx=12)

        self.status = ttk.Label(root, text="Conectando…")
        self.status.pack(fill="x", padx=6)
        self.nb = ttk.Notebook(root)
        self.nb.pack(fill="both", expand=True, padx=6, pady=6)

        mf = ttk.Frame(self.nb, padding=6)
        self.nb.add(mf, text="Máquinas")
        bar = ttk.Frame(mf)
        bar.pack(fill="x")
        for text, fn in (("Conectar", self.connect), ("Chat", lambda: self.open_chat(self.sel_machine())),
                         ("Enviar arquivo", lambda: self.send_file(self.sel_machine())), ("Atualizar", self.refresh)):
            ttk.Button(bar, text=text, command=fn).pack(side="left", padx=2, pady=2)
        cols = ("status", "nome", "usuario", "so", "ip", "sessao")
        self.mtree = ttk.Treeview(mf, columns=cols, show="headings")
        for c, t, w in zip(cols, ("Status", "Máquina", "Usuário", "Sistema", "IP", "Sessão"), (70, 180, 160, 260, 130, 90)):
            self.mtree.heading(c, text=t)
            self.mtree.column(c, width=w)
        self.mtree.pack(fill="both", expand=True)
        self.mtree.bind("<Double-1>", lambda e: self.connect())

        tf = ttk.Frame(self.nb, padding=6)
        self.nb.add(tf, text="Chamados")
        self.only_mine = tk.BooleanVar(value=False)
        bar = ttk.Frame(tf)
        bar.pack(fill="x")
        for text, fn in (("Assumir", lambda: self.ticket_update(assignedTo=admin["id"], status="em_atendimento")),
                         ("Fechar chamado", lambda: self.ticket_update(status="fechado")),
                         ("Reabrir", lambda: self.ticket_update(status="em_atendimento")),
                         ("Conectar à máquina", lambda: self.connect(self.sel_ticket() and self.sel_ticket()["machineId"]))):
            ttk.Button(bar, text=text, command=fn).pack(side="left", padx=2, pady=2)
        ttk.Checkbutton(bar, text="Só meus", variable=self.only_mine, command=self.render).pack(side="left", padx=10)
        cols = ("num", "titulo", "status", "usuario", "maquina", "resp")
        self.ttree = ttk.Treeview(tf, columns=cols, show="headings", height=8)
        for c, t, w in zip(cols, ("#", "Assunto", "Status", "Usuário", "Máquina", "Responsável"), (50, 280, 120, 150, 150, 150)):
            self.ttree.heading(c, text=t)
            self.ttree.column(c, width=w)
        self.ttree.pack(fill="x")
        self.ttree.bind("<<TreeviewSelect>>", lambda e: self.show_ticket())
        self.tbox = tk.Text(tf, state="disabled", wrap="word", height=10, relief="flat", padx=8, pady=6)
        self.tbox.pack(fill="both", expand=True, pady=4)
        row = ttk.Frame(tf)
        row.pack(fill="x")
        self.t_in = ttk.Entry(row)
        self.t_in.pack(side="left", fill="x", expand=True)
        self.t_in.bind("<Return>", lambda e: self.reply())
        ttk.Button(row, text="Responder", command=self.reply).pack(side="left", padx=4)

        self.link = Link(api.server, lambda: {"type": "hello", "role": "admin", "token": api.token}, self.q.put)
        self.refresh()
        root.after(30, self.pump)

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
        try:
            self.machines, self.tickets, self.admins = self.api("/machines"), self.api("/tickets"), self.api("/admins")
        except Exception as e:
            self.status.config(text=f"Erro ao carregar: {e}")
        self.render()

    def mname(self, mid):
        m = next((x for x in self.machines if x["id"] == mid), None)
        return (m.get("alias") or m.get("info", {}).get("hostname") or mid) if m else mid

    def render(self):
        sel_m, sel_t = self.mtree.selection(), self.ttree.selection()
        self.mtree.delete(*self.mtree.get_children())
        for m in sorted(self.machines, key=lambda m: not m["online"]):
            i = m.get("info", {})
            self.mtree.insert("", "end", iid=m["id"], values=(
                "● Online" if m["online"] else "Offline", self.mname(m["id"]), (m.get("user") or {}).get("name", "—"),
                i.get("os", ""), m.get("ip", ""), "em sessão" if m.get("inSession") else ""))
        users = {m["id"]: (m.get("user") or {}).get("name", "—") for m in self.machines}
        admins = {a["id"]: a["name"] for a in self.admins}
        self.ttree.delete(*self.ttree.get_children())
        for t in sorted(sorted(self.tickets, key=lambda t: t["updatedAt"], reverse=True), key=lambda t: t["status"] == "fechado"):
            if self.only_mine.get() and t.get("assignedTo") != self.admin["id"]:
                continue
            self.ttree.insert("", "end", iid=t["id"], values=(t["number"], t["title"], STATUS.get(t["status"]), users.get(t["machineId"], "—"),
                                                               self.mname(t["machineId"]), admins.get(t.get("assignedTo"), "—")))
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
            return
        if mid in self.viewers:
            return self.viewers[mid].win.lift()
        self.viewers[mid] = Viewer(self, mid)

    def open_chat(self, mid):
        if not mid:
            return
        if mid in self.chats:
            return self.chats[mid].win.lift()
        self.chats[mid] = ChatWin(self, mid)

    def send_file(self, mid):
        if not mid:
            return
        path = filedialog.askopenfilename(title="Arquivo para enviar")
        if not path:
            return
        if os.path.getsize(path) > MAX_FILE:
            return messagebox.showerror("Arquivo", "Limite de 50 MB por arquivo.")
        with open(path, "rb") as f:
            data = base64.b64encode(f.read()).decode()
        ok = self.link.send({"type": "file", "machineId": mid, "name": os.path.basename(path), "data": data})
        messagebox.showinfo("Arquivo", "Enviado para Downloads\\RemoteSup do usuário." if ok else "Sem conexão com o servidor.")

    def ticket_update(self, **body):
        t = self.sel_ticket()
        if t:
            try:
                self.api(f"/tickets/{t['id']}", "PUT", body)
            except Exception as e:
                messagebox.showerror("Chamado", str(e))
            self.refresh()

    def show_ticket(self):
        t = self.sel_ticket()
        self.tbox.config(state="normal")
        self.tbox.delete("1.0", "end")
        if t:
            for m in t["messages"]:
                self.tbox.insert("end", f"{m['from']} ({m['at'][:16].replace('T', ' ')}):\n{m['text']}\n\n")
            self.tbox.see("end")
        self.tbox.config(state="disabled")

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
            self.status.config(text="Conectado ao servidor")
            for v in self.viewers.values():  # resume remote sessions after our own link dropped
                v.start()
        elif t == "_disconnected":
            self.status.config(text="Sem conexão — tentando novamente…")
        elif t == "update":
            threading.Thread(target=self.auto_update, args=(m["sha256"],), daemon=True).start()
        elif t == "_updated":
            if messagebox.askyesno("Atualização", "Nova versão do app instalada.\n\nReiniciar agora? (acessos remotos abertos serão fechados)"):
                subprocess.Popen([sys.executable])
                self.root.destroy()
        elif t == "_update_failed":
            self.status.config(text="Falha ao atualizar o app: " + m["error"])
        elif t == "error":
            messagebox.showerror("Servidor", m.get("error", "") + "\nFaça login novamente.")
            self.root.destroy()
        elif t == "refresh":
            self.refresh()
            online = {m["id"] for m in self.machines if m["online"]}
            for v in list(self.viewers.values()):
                if v.waiting and v.mid in online:
                    v.start()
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
            self.refresh()
            self.root.deiconify()
            self.root.lift()
            self.root.bell()
            if m.get("ticketId") and self.ttree.exists(m["ticketId"]):
                self.nb.select(1)
                self.ttree.selection_set(m["ticketId"])
                self.ttree.see(m["ticketId"])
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
