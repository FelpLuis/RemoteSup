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
from tkinter import messagebox, simpledialog, ttk

import mss
import psutil
import pyautogui
from PIL import Image

from common import Link, app_dir, brand, data_dir, load_json, save_json, update_exe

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
    def __init__(self, root):
        self.root, self.tickets, self.sel = root, [], None
        root.title("UpDown Suporte")
        root.geometry("580x580")
        brand(root, "suporte remoto")
        root.protocol("WM_DELETE_WINDOW", root.iconify)  # closing only minimizes; the agent must keep running

        self.banner = tk.Label(root, text="", bg="#dc2626", fg="white", font=("Segoe UI", 10, "bold"))
        nb = ttk.Notebook(root)
        nb.pack(fill="both", expand=True, padx=6, pady=6)
        self.nb = nb

        home = ttk.Frame(nb, padding=12)
        nb.add(home, text="Início")
        self.status = tk.StringVar(value="Conectando…")
        self.user = tk.StringVar(value="—")
        self.mid = tk.StringVar(value=state.get("machineId", "—"))
        for label, var in (("Status", self.status), ("ID da máquina", self.mid), ("Usuário vinculado", self.user)):
            ttk.Label(home, text=label, foreground="#666").pack(anchor="w", pady=(8, 0))
            ttk.Label(home, textvariable=var, font=("Segoe UI", 12)).pack(anchor="w")
        ttk.Label(home, text="\nQuando um técnico se conectar, uma faixa vermelha aparece no topo desta janela.\n"
                             "Você pode encerrar o acesso a qualquer momento.", foreground="#666", wraplength=520).pack(anchor="w")
        self.stop_btn = ttk.Button(home, text="Encerrar acesso remoto", command=self.stop_session)

        chat = ttk.Frame(nb, padding=6)
        nb.add(chat, text="Chat")
        self.chat_box = tk.Text(chat, state="disabled", wrap="word", height=15, relief="flat", padx=8, pady=6)
        self.chat_box.pack(fill="both", expand=True)
        row = ttk.Frame(chat)
        row.pack(fill="x", pady=4)
        self.chat_in = ttk.Entry(row)
        self.chat_in.pack(side="left", fill="x", expand=True)
        self.chat_in.bind("<Return>", lambda e: self.send_chat())
        ttk.Button(row, text="Enviar", command=self.send_chat).pack(side="left", padx=4)

        tk_ = ttk.Frame(nb, padding=6)
        nb.add(tk_, text="Chamados")
        top = ttk.Frame(tk_)
        top.pack(fill="x")
        ttk.Button(top, text="Abrir novo chamado", command=self.new_ticket).pack(side="left")
        self.tlist = tk.Listbox(tk_, height=6, relief="flat", selectbackground="#2100cf")
        self.tlist.pack(fill="x", pady=4)
        self.tlist.bind("<<ListboxSelect>>", lambda e: self.show_ticket())
        self.tbox = tk.Text(tk_, state="disabled", wrap="word", height=10, relief="flat", padx=8, pady=6)
        self.tbox.pack(fill="both", expand=True)
        row = ttk.Frame(tk_)
        row.pack(fill="x", pady=4)
        self.t_in = ttk.Entry(row)
        self.t_in.pack(side="left", fill="x", expand=True)
        self.t_in.bind("<Return>", lambda e: self.reply_ticket())
        ttk.Button(row, text="Responder", command=self.reply_ticket).pack(side="left", padx=4)

        root.after(50, self.pump)

    def write(self, box, text):
        box.config(state="normal")
        box.insert("end", text)
        box.see("end")
        box.config(state="disabled")

    def alert(self, tab):
        self.root.deiconify()
        self.root.lift()
        self.root.bell()
        self.nb.select(tab)

    def pump(self):
        while not ui.empty():
            self.handle(ui.get())
        self.root.after(50, self.pump)

    def handle(self, m):
        t = m.get("type")
        if t == "_connected":
            self.status.set("Conectado ao suporte")
        elif t == "_disconnected":
            self.status.set("Sem conexão — tentando novamente…")
            self.set_session(None)
        elif t == "error":
            self.status.set("Erro: " + m.get("error", ""))
        elif t == "welcome":
            self.mid.set(m["machineId"])
            self.chat_box.config(state="normal")
            self.chat_box.delete("1.0", "end")
            for c in m.get("chat", []):
                self.write(self.chat_box, f"{c['from']}: {c['text']}\n")
        elif t == "state":
            u = m.get("user")
            self.user.set(u["name"] if u else "Nenhum (aguardando vínculo pelo administrador)")
            self.tickets = m.get("tickets", [])
            self.render_tickets()
        elif t == "chat":
            self.write(self.chat_box, f"{m['from']}: {m['text']}\n")
            if m.get("side") == "admin":
                self.alert(1)
        elif t == "session_start":
            self.set_session(m.get("admin"))
        elif t == "session_stop":
            self.set_session(None)
        elif t == "file_saved":
            messagebox.showinfo("UpDown Suporte", f"{m.get('from')} enviou um arquivo:\n{m['path']}")

    def set_session(self, admin):
        if admin:
            self.banner.config(text=f"● {admin} está acessando este computador")
            self.banner.pack(fill="x", before=self.nb)
            self.stop_btn.pack(anchor="w", pady=10)
        else:
            self.banner.pack_forget()
            self.stop_btn.pack_forget()

    def stop_session(self):
        streamer.active = False
        link.send({"type": "session_stop"})
        self.set_session(None)

    def send_chat(self):
        text = self.chat_in.get().strip()
        if text and link.send({"type": "chat", "text": text}):
            self.chat_in.delete(0, "end")

    def new_ticket(self):
        title = simpledialog.askstring("Novo chamado", "Assunto:", parent=self.root)
        if not title:
            return
        text = simpledialog.askstring("Novo chamado", "Descreva o problema:", parent=self.root) or ""
        if not link.send({"type": "ticket_new", "title": title, "text": text}):
            messagebox.showerror("UpDown Suporte", "Sem conexão com o servidor.")

    STATUS = {"aberto": "Aberto", "em_atendimento": "Em atendimento", "fechado": "Fechado"}

    def render_tickets(self):
        old = {t["id"]: len(t["messages"]) for t in getattr(self, "_last", [])}
        self.tlist.delete(0, "end")
        for t in reversed(self.tickets):
            self.tlist.insert("end", f"#{t['number']} [{self.STATUS.get(t['status'], t['status'])}] {t['title']}")
        if any(t["id"] in old and len(t["messages"]) > old[t["id"]] and t["messages"][-1]["side"] == "admin" for t in self.tickets):
            self.alert(2)
        self._last = self.tickets
        self.show_ticket()

    def current(self):
        sel = self.tlist.curselection()
        if sel:
            self.sel = list(reversed(self.tickets))[sel[0]]["id"]
        return next((t for t in self.tickets if t["id"] == self.sel), None)

    def show_ticket(self):
        t = self.current()
        self.tbox.config(state="normal")
        self.tbox.delete("1.0", "end")
        if t:
            for msg in t["messages"]:
                self.write(self.tbox, f"{msg['from']} ({msg['at'][:16].replace('T', ' ')}):\n{msg['text']}\n\n")
        self.tbox.config(state="disabled")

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
