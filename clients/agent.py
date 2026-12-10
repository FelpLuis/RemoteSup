"""UpDown Suporte agent: runs on the user's PC. Shares screen/input with the support team, chat and tickets.

Windows: `UpDownSuporte.exe` installs/starts the service; the service runs `--session` in the user's session.
`--uninstall` removes the service. On other OSes (dev) it just runs the window.
"""
import base64
import io
import os
import platform
import queue
import socket
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

import mss
import psutil
import pyautogui
from PIL import Image

from common import (BAD, CARD, LINE, MUTED, ChatView, Link, StatusPill, app_dir, brand, card, data_dir, load_json, save_json,
                    stripe, update_exe, when)

pyautogui.FAILSAFE = False  # admin's mouse in a corner must not abort input
pyautogui.PAUSE = 0

WIN = sys.platform == "win32"
if WIN:
    import winservice
CFG = load_json(os.path.join(app_dir(), "config.json"), {})
# ProgramData: the same machine identity whatever account (SYSTEM via service, or a user) runs the agent
STATE_DIR = os.path.join(os.environ["ProgramData"], "UpDownSuporte") if WIN else data_dir()
os.makedirs(STATE_DIR, exist_ok=True)
STATE_FILE = os.path.join(STATE_DIR, "agent.json")
state = load_json(STATE_FILE, {})
ui = queue.Queue()  # messages for the Tk thread
WHOAMI = 77


def local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))  # UDP connect sends nothing; just picks the outbound interface
        return s.getsockname()[0]
    except OSError:
        return ""


def machine_info():
    mem, disk = psutil.virtual_memory(), psutil.disk_usage(os.environ.get("SystemDrive", "/") + "\\" if sys.platform == "win32" else "/")
    return {
        "hostname": socket.gethostname(), "winUser": winservice.console_user() if WIN else os.environ.get("USER", ""),
        "os": f"{platform.system()} {platform.release()} ({platform.version()})",
        "cpu": platform.processor(), "cores": psutil.cpu_count(),
        "ramTotal": mem.total, "ramPercent": mem.percent,
        "diskTotal": disk.total, "diskFree": disk.free,
        "localIp": local_ip(), "agentVersion": "1.0",
    }


def follow_input_desktop():
    return WIN and winservice.follow_input_desktop()


class Streamer:
    def __init__(self):
        self.active = False

    def start(self):
        if not self.active:
            self.active = True
            threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        follow_input_desktop()
        sct = mss.mss()  # mss must live in the thread that grabs
        while self.active:
            t = time.time()
            if follow_input_desktop():  # logon screen / UAC came up (or went away): grab from the new desktop
                sct.close()
                sct = mss.mss()
            mon = sct.monitors[1]  # shortcut: primary monitor only; add a monitor picker if multi-screen support is needed
            try:
                shot = sct.grab(mon)
                im = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
                im.thumbnail((1600, 1600))
                buf = io.BytesIO()
                im.save(buf, "JPEG", quality=55)
                # shortcut: full JPEG every ~8 fps, no diffing/backpressure; fine on LAN, use a video codec for slow links.
                link.send({"type": "frame", "data": base64.b64encode(buf.getvalue()).decode()})
            except Exception as e:  # grab fails for a moment while desktops switch; keep streaming
                print("captura:", e)
            time.sleep(max(0, 0.12 - (time.time() - t)))
        sct.close()


streamer = Streamer()


def do_input(m):
    follow_input_desktop()
    w, h = pyautogui.size()
    k = m.get("kind")
    if k in ("move", "down", "up"):
        pyautogui.moveTo(int(m["x"] * w), int(m["y"] * h))
    if k == "down":
        pyautogui.mouseDown(button=m.get("button", "left"))
    elif k == "up":
        pyautogui.mouseUp(button=m.get("button", "left"))
    elif k == "wheel":
        pyautogui.scroll(int(m["delta"]))
    elif k == "keydown":
        pyautogui.keyDown(m["key"])
    elif k == "keyup":
        pyautogui.keyUp(m["key"])


def save_file(m):
    # Public Downloads on Windows: the agent may run as SYSTEM, whose own home the user can't see
    folder = os.path.join(os.environ.get("PUBLIC") or os.path.expanduser("~"), "Downloads", "UpDownSuporte")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, os.path.basename(m["name"]) or "arquivo")  # basename: never let a sender write outside the folder
    with open(path, "wb") as f:
        f.write(base64.b64decode(m["data"]))
    link.send({"type": "chat", "text": f"[arquivo recebido de {m.get('from')}: {path}]"})
    return path


def on_message(m):
    t = m.get("type")
    try:
        if t == "input":
            return do_input(m)
        if t == "session_start":
            streamer.start()
        elif t == "session_stop":
            streamer.active = False
        elif t == "file":
            m = {"type": "file_saved", "path": save_file(m), "from": m.get("from")}
        elif t == "welcome":
            state.update(machineId=m["machineId"], token=m["token"])
            save_json(STATE_FILE, state)
        elif t == "_disconnected":
            streamer.active = False
        elif t == "update":
            pending_update["sha"] = m["sha256"]  # a newer publish while waiting replaces the older one
            if not pending_update["running"]:
                pending_update["running"] = True
                threading.Thread(target=auto_update, daemon=True).start()
    except Exception as e:
        print("erro:", e)
    ui.put(m)


pending_update = {"sha": None, "running": False}


def auto_update():
    """Install the build published in the panel, once no remote session is running."""
    try:
        while streamer.active:
            time.sleep(30)  # never cut an ongoing remote session
        if update_exe(CFG["server"], "agent", pending_update["sha"], WHOAMI) and WIN:
            winservice.restart()
    except Exception as e:
        print("atualização:", e)
    finally:
        pending_update["running"] = False


def hello():
    return {"type": "hello", "role": "agent", "token": state.get("token"), "enrollKey": CFG.get("enrollKey"), "info": machine_info()}


# ---------------- UI ----------------
class App:
    STATUS = {"aberto": "Aberto", "em_atendimento": "Em atendimento", "fechado": "Fechado"}

    def __init__(self, root):
        self.root, self.tickets, self.sel, self._last, self.unread = root, [], None, [], False
        root.title("UpDown Suporte")
        root.geometry("660x640")
        root.minsize(560, 520)
        bar = brand(root, "suporte remoto")
        self.pill = StatusPill(bar)
        self.pill.set("Conectando…", "warn")
        root.protocol("WM_DELETE_WINDOW", root.iconify)  # closing only minimizes; the agent must keep running

        # red strip while a technician is connected, with the stop button always in reach
        self.banner = tk.Frame(root, bg=BAD)
        self.banner_text = tk.Label(self.banner, bg=BAD, fg="white", font=("Segoe UI", 10, "bold"), anchor="w")
        self.banner_text.pack(side="left", padx=14, pady=8, fill="x", expand=True)
        stop = tk.Label(self.banner, text="Encerrar acesso", bg="white", fg=BAD, font=("Segoe UI", 9, "bold"), padx=10, pady=3, cursor="hand2")
        stop.pack(side="right", padx=12)
        stop.bind("<Button-1>", lambda e: self.stop_session())

        self.nb = nb = ttk.Notebook(root)
        nb.pack(fill="both", expand=True, padx=12, pady=(10, 12))
        nb.bind("<<NotebookTabChanged>>", lambda e: self.tab_changed())

        # --- Início ---
        home = ttk.Frame(nb, style="Card.TFrame", padding=24)
        nb.add(home, text="Início")
        self.hello = ttk.Label(home, text="Olá!", style="Title.TLabel")
        self.hello.pack(anchor="w")
        ttk.Label(home, text="Este computador conta com o suporte remoto da UpDown. Fale com a equipe pelo chat\n"
                             "ou abra um chamado — você será avisado quando responderem.", style="CardMuted.TLabel", font=("Segoe UI", 10)).pack(anchor="w", pady=(4, 18))
        acts = ttk.Frame(home, style="Card.TFrame")
        acts.pack(anchor="w", pady=(0, 22))
        ttk.Button(acts, text="Falar com o suporte", command=lambda: nb.select(1)).pack(side="left")
        ttk.Button(acts, text="Abrir chamado", style="Ghost.TButton", command=self.new_ticket).pack(side="left", padx=8)
        grid = tk.Frame(home, bg=CARD)
        grid.pack(fill="x")
        self.vars = {}
        for i, (key, label) in enumerate((("pc", "Computador"), ("user", "Usuário"), ("mid", "ID da máquina"), ("status", "Conexão"))):
            cell = tk.Frame(grid, bg=CARD, highlightthickness=1, highlightbackground=LINE)
            cell.grid(row=i // 2, column=i % 2, sticky="nsew", padx=(0, 10) if i % 2 == 0 else 0, pady=(0, 10))
            tk.Label(cell, text=label.upper(), bg=CARD, fg=MUTED, font=("Segoe UI", 8, "bold")).pack(anchor="w", padx=12, pady=(10, 0))
            self.vars[key] = tk.StringVar(value="—")
            tk.Label(cell, textvariable=self.vars[key], bg=CARD, font=("Segoe UI", 11), wraplength=250, justify="left").pack(anchor="w", padx=12, pady=(0, 10))
        grid.columnconfigure((0, 1), weight=1, uniform="c")
        self.vars["pc"].set(socket.gethostname())
        self.vars["mid"].set(state.get("machineId", "—"))
        self.vars["status"].set("Conectando…")
        ttk.Label(home, text="Quando um técnico acessar este computador, uma faixa vermelha aparece no topo desta janela.\n"
                             "Você pode encerrar o acesso a qualquer momento.", style="CardMuted.TLabel").pack(anchor="w", side="bottom")

        # --- Chat ---
        chat = ttk.Frame(nb, style="Card.TFrame", padding=12)
        nb.add(chat, text="Chat")
        self.chat_view = ChatView(chat, "Escreva para a equipe de suporte — respondemos por aqui.")
        self.chat_view.pack(fill="both", expand=True)
        row = ttk.Frame(chat, style="Card.TFrame")
        row.pack(fill="x", pady=(10, 0))
        self.chat_in = ttk.Entry(row)
        self.chat_in.pack(side="left", fill="x", expand=True)
        self.chat_in.bind("<Return>", lambda e: self.send_chat())
        ttk.Button(row, text="Enviar", command=self.send_chat).pack(side="left", padx=(8, 0))

        # --- Chamados ---
        tk_ = ttk.Frame(nb, style="Card.TFrame", padding=12)
        nb.add(tk_, text="Chamados")
        top = ttk.Frame(tk_, style="Card.TFrame")
        top.pack(fill="x", pady=(0, 8))
        ttk.Label(top, text="Seus chamados", style="H.TLabel").pack(side="left")
        ttk.Button(top, text="+ Novo chamado", command=self.new_ticket).pack(side="right")
        self.tlist = ttk.Treeview(tk_, columns=("n", "t", "s"), show="headings", height=4, selectmode="browse")
        for c, t, w, st in (("n", "#", 50, False), ("t", "Assunto", 330, True), ("s", "Status", 130, False)):
            self.tlist.heading(c, text=t, anchor="w")
            self.tlist.column(c, width=w, stretch=st, anchor="w")
        self.tlist.pack(fill="x")
        self.tlist.bind("<<TreeviewSelect>>", lambda e: self.show_ticket())
        self.tview = ChatView(tk_, "Selecione um chamado para ver a conversa.")
        self.tview.pack(fill="both", expand=True, pady=(10, 0))
        row = ttk.Frame(tk_, style="Card.TFrame")
        row.pack(fill="x", pady=(10, 0))
        self.t_in = ttk.Entry(row)
        self.t_in.pack(side="left", fill="x", expand=True)
        self.t_in.bind("<Return>", lambda e: self.reply_ticket())
        ttk.Button(row, text="Responder", command=self.reply_ticket).pack(side="left", padx=(8, 0))

        root.after(50, self.pump)

    def alert(self, tab):
        self.root.deiconify()
        self.root.lift()
        self.root.bell()
        if self.nb.index("current") != tab:
            self.nb.tab(tab, text=self.nb.tab(tab, "text").rstrip(" ●") + " ●")  # unread marker until the tab is opened

    def tab_changed(self):
        i = self.nb.index("current")
        self.nb.tab(i, text=self.nb.tab(i, "text").rstrip(" ●"))

    def pump(self):
        while not ui.empty():
            self.handle(ui.get())
        self.root.after(50, self.pump)

    def chat_line(self, c):
        mine = c.get("side") == "user"
        self.chat_view.add("Você" if mine else c["from"], c["text"], when(c.get("at")), "me" if mine else "them")

    def handle(self, m):
        t = m.get("type")
        if t == "_connected":
            self.pill.set("Conectado", "ok")
            self.vars["status"].set("Conectado ao suporte")
        elif t == "_disconnected":
            self.pill.set("Sem conexão", "bad")
            self.vars["status"].set("Sem conexão — tentando novamente…")
            self.set_session(None)
        elif t == "error":
            self.pill.set("Erro", "bad")
            self.vars["status"].set("Erro: " + m.get("error", ""))
        elif t == "welcome":
            self.vars["mid"].set(m["machineId"])
            self.chat_view.clear()
            for c in m.get("chat", []):
                self.chat_line(c)
        elif t == "state":
            u = m.get("user")
            self.vars["user"].set(u["name"] if u else "Aguardando vínculo pelo suporte")
            self.hello.config(text=f"Olá, {u['name'].split()[0]}!" if u else "Olá!")
            self.tickets = m.get("tickets", [])
            self.render_tickets()
        elif t == "chat":
            self.chat_line(m)
            if m.get("side") == "admin":
                self.alert(1)
        elif t == "session_start":
            self.set_session(m.get("admin"))
        elif t == "session_stop":
            self.set_session(None)
        elif t == "file_saved":
            messagebox.showinfo("UpDown Suporte", f"{m.get('from')} enviou um arquivo para você:\n\n{m['path']}")

    def set_session(self, admin):
        if admin:
            self.banner_text.config(text=f"●  {admin} está acessando este computador")
            self.banner.pack(fill="x", before=self.nb)
            self.root.deiconify()
        else:
            self.banner.pack_forget()

    def stop_session(self):
        streamer.active = False
        link.send({"type": "session_stop"})
        self.set_session(None)

    def send_chat(self):
        text = self.chat_in.get().strip()
        if text and link.send({"type": "chat", "text": text}):
            self.chat_in.delete(0, "end")

    def new_ticket(self):
        """One dialog with subject + description instead of two prompts."""
        win = tk.Toplevel(self.root)
        win.title("Novo chamado")
        win.configure(bg=CARD)
        win.transient(self.root)
        win.resizable(False, False)
        body = ttk.Frame(win, style="Card.TFrame", padding=20)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="Abrir chamado", style="Title.TLabel").pack(anchor="w")
        ttk.Label(body, text="Conte o que está acontecendo. A equipe responde aqui no app.", style="CardMuted.TLabel").pack(anchor="w", pady=(2, 14))
        ttk.Label(body, text="Assunto", style="Card.TLabel", font=("Segoe UI", 9, "bold")).pack(anchor="w")
        title = ttk.Entry(body, width=52)
        title.pack(fill="x", pady=(3, 10))
        ttk.Label(body, text="Descrição", style="Card.TLabel", font=("Segoe UI", 9, "bold")).pack(anchor="w")
        desc = tk.Text(body, height=6, width=52, wrap="word", font=("Segoe UI", 10), relief="flat", highlightthickness=1,
                       highlightbackground=LINE, highlightcolor="#2100cf", padx=8, pady=6)
        desc.pack(fill="x", pady=(3, 6))
        err = ttk.Label(body, text="", style="Card.TLabel", foreground=BAD)
        err.pack(anchor="w")

        def ok(_=None):
            if not title.get().strip():
                return err.config(text="Informe o assunto.")
            if not link.send({"type": "ticket_new", "title": title.get().strip(), "text": desc.get("1.0", "end").strip()}):
                return err.config(text="Sem conexão com o servidor. Tente novamente em instantes.")
            win.destroy()
            self.nb.select(2)

        btns = ttk.Frame(body, style="Card.TFrame")
        btns.pack(fill="x", pady=(10, 0))
        ttk.Button(btns, text="Abrir chamado", command=ok).pack(side="right")
        ttk.Button(btns, text="Cancelar", style="Ghost.TButton", command=win.destroy).pack(side="right", padx=8)
        title.bind("<Return>", lambda e: desc.focus_set())
        win.bind("<Escape>", lambda e: win.destroy())
        title.focus_set()
        win.grab_set()

    def render_tickets(self):
        old = {t["id"]: len(t["messages"]) for t in self._last}
        self.tlist.delete(*self.tlist.get_children())
        for t in sorted(self.tickets, key=lambda t: (t["status"] == "fechado", -t["number"])):
            self.tlist.insert("", "end", iid=t["id"], values=(t["number"], t["title"], self.STATUS.get(t["status"], t["status"])), tags=(t["status"],))
        stripe(self.tlist)
        if any(t["id"] in old and len(t["messages"]) > old[t["id"]] and t["messages"][-1]["side"] == "admin" for t in self.tickets):
            self.alert(2)
        new = [t["id"] for t in self.tickets if t["id"] not in old]
        if self._last and new:
            self.sel = new[-1]  # the ticket the user just opened
        self._last = self.tickets
        if self.sel and self.tlist.exists(self.sel):
            self.tlist.selection_set(self.sel)
        self.show_ticket()

    def current(self):
        s = self.tlist.selection()
        if s:
            self.sel = s[0]
        return next((t for t in self.tickets if t["id"] == self.sel), None)

    def show_ticket(self):
        t = self.current()
        shown = (t["id"], len(t["messages"])) if t else None
        if shown == getattr(self, "_shown", None):
            return  # nothing new; keep the scroll position
        self._shown = shown
        self.tview.clear()
        for msg in t["messages"] if t else []:
            mine = msg["side"] == "user"
            self.tview.add("Você" if mine else msg["from"], msg["text"], when(msg.get("at")), "me" if mine else "them")

    def reply_ticket(self):
        t, text = self.current(), self.t_in.get().strip()
        if t and text and link.send({"type": "ticket_msg", "ticketId": t["id"], "text": text}):
            self.t_in.delete(0, "end")


if __name__ == "__main__":
    arg = sys.argv[1] if len(sys.argv) > 1 else ""
    if arg == "--whoami":  # auto-update checks a downloaded build is really this app before installing it
        sys.exit(WHOAMI)
    if WIN and arg == "--service":
        winservice.run_service()
        sys.exit()
    if WIN and arg == "--uninstall":
        tk.Tk().withdraw()
        ok = winservice.uninstall()
        messagebox.showinfo("UpDown Suporte", "Serviço removido." if ok else "Serviço não estava instalado.")
        sys.exit()
    if WIN and getattr(sys, "frozen", False) and arg != "--session":
        # double-click / deploy: put the service in place; it opens this app in the user's session by itself
        if not winservice.is_running():
            tk.Tk().withdraw()
            try:
                winservice.install()
                messagebox.showinfo("UpDown Suporte", "Suporte remoto instalado e ativo.\nA janela abre em alguns segundos.")
            except Exception as e:
                messagebox.showerror("UpDown Suporte", f"Falha ao instalar o serviço:\n{e}")
        sys.exit()
    if WIN and not winservice.single_instance():
        sys.exit()
    if not CFG.get("server"):
        tk.Tk().withdraw()
        messagebox.showerror("UpDown Suporte", f"config.json não encontrado ou sem 'server' em {app_dir()}")
        sys.exit(1)
    root = tk.Tk()
    App(root)
    link = Link(CFG["server"], hello, on_message)
    root.mainloop()
