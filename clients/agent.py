"""UpDown Suporte agent: runs on the user's PC. Shares screen/input with the support team, chat and tickets.

Windows: `UpDownSuporte.exe` installs/starts the service; the service runs `--session` in the user's session.
`--uninstall` removes the service. On other OSes (dev) it just runs the window.
"""
import base64
import ctypes
import glob
import hashlib
import io
import os
import platform
import queue
import shutil
import socket
import sys
import threading
import zlib
import time
import tkinter as tk
import urllib.request
from tkinter import messagebox, ttk

import mss
import winusers
import psutil
import pyautogui
from ffpyplayer.player import MediaPlayer
from PIL import Image, ImageTk

from common import (BAD, BG, asset, CARD, CYAN, FONT, LILAC, LINE, MUTED, SIDE, SOFT, TXT, ChatView, Link, Shell, StatusPill, app_dir,
                    card, data_dir, entry_row, load_json, px, save_json, ssl_context, stripe, tile, update_exe, when, win11)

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
        self.acks = False  # viewer confirms each frame: never more than one frame in flight, so no backlog/lag
        self.ack = threading.Event()

    def start(self, acks=False):
        self.acks = acks
        self.ack.set()
        if not self.active:
            self.active = True
            threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        follow_input_desktop()
        sct = mss.mss()  # mss must live in the thread that grabs
        last, idle = None, 0
        while self.active:
            if self.acks and not self.ack.wait(3):  # viewer gone quiet: keep going slowly rather than stall forever
                self.ack.set()
            t = time.time()
            if follow_input_desktop():  # logon screen / UAC came up (or went away): grab from the new desktop
                sct.close()
                sct = mss.mss()
            mon = sct.monitors[1]  # shortcut: primary monitor only; add a monitor picker if multi-screen support is needed
            try:
                shot = sct.grab(mon)
                crc = zlib.crc32(shot.bgra)
                idle = idle + 1 if crc == last else 0
                if 0 < idle < 20:  # screen unchanged: send nothing (a refresh every ~2s covers a lost frame)
                    time.sleep(0.1)
                    continue
                last = crc
                im = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
                im.thumbnail((1600, 1600))
                buf = io.BytesIO()
                im.save(buf, "JPEG", quality=55)
                # shortcut: whole JPEG per change, paced by the viewer's acks; a video codec would need less bandwidth.
                self.ack.clear()
                link.send({"type": "frame", "data": base64.b64encode(buf.getvalue()).decode()})
            except Exception as e:  # grab fails for a moment while desktops switch; keep streaming
                print("captura:", e)
            time.sleep(max(0, 0.12 - (time.time() - t)))
        sct.close()


streamer = Streamer()


# Windows treats these as numpad keys unless flagged "extended": with NumLock on it then fakes Shift up/down
# around them, and Shift+arrow selections leave Shift logically stuck on the remote PC.
EXTENDED = {"left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28, "home": 0x24, "end": 0x23, "pageup": 0x21,
            "pagedown": 0x22, "insert": 0x2D, "delete": 0x2E}
held = set()  # keys the technician holds down right now, released if the session drops mid-press


def key(name, down):
    (held.add if down else held.discard)(name)
    if WIN and name in EXTENDED:
        ctypes.windll.user32.keybd_event(EXTENDED[name], 0, 0x1 | (0 if down else 0x2), 0)
    else:
        (pyautogui.keyDown if down else pyautogui.keyUp)(name)


def release_keys():
    for name in held | {"shiftleft", "shiftright", "ctrlleft", "ctrlright", "altleft", "altright"}:
        try:
            key(name, False)
        except Exception:
            pass
    held.clear()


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
    elif k in ("keydown", "keyup"):
        key(m["key"], k == "keydown")
    elif k == "release":
        release_keys()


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
        if t == "winusers":  # Windows accounts can take seconds: never hold up the link thread
            return threading.Thread(target=winusers_job, args=(m,), daemon=True).start()
        if t == "alert" and not m.get("review"):  # receipt right away, from the link thread: the report shows it as delivered
            link.send({"type": "alert_seen", "id": m.get("id"), "round": m.get("round")})
        if t == "alert" and m.get("video"):  # shown once the video is here
            return threading.Thread(target=video_job, args=(m,), daemon=True).start()
        if t == "frame_ack":
            return streamer.ack.set()
        if t == "session_start":
            streamer.start(bool(m.get("acks")))
        elif t == "session_stop":
            streamer.active = False
            release_keys()
        elif t == "file":
            m = {"type": "file_saved", "path": save_file(m), "from": m.get("from")}
        elif t == "welcome":
            state.update(machineId=m["machineId"], token=m["token"])
            save_json(STATE_FILE, state)
        elif t == "_disconnected":
            streamer.active = False
            if held:
                release_keys()
        elif t == "update":
            pending_update["sha"] = m["sha256"]  # a newer publish while waiting replaces the older one
            if not pending_update["running"]:
                pending_update["running"] = True
                threading.Thread(target=auto_update, daemon=True).start()
    except Exception as e:
        print("erro:", e)
    ui.put(m)


video_lock = threading.Lock()  # one download at a time; the server re-sends the alert on every reconnect


def fetch_video(sha):
    """Path of the alert's video, downloaded once and kept for repeated alerts."""
    folder = os.path.join(STATE_DIR, "videos")
    os.makedirs(folder, exist_ok=True)
    for old in glob.glob(os.path.join(folder, "*")):
        try:
            if time.time() - os.path.getmtime(old) > 30 * 86400:
                os.remove(old)
        except OSError:  # playing right now
            pass
    path = os.path.join(folder, sha + ".mp4")
    if not os.path.exists(path):
        req = urllib.request.Request(f"{CFG['server'].rstrip('/')}/alert-video/{sha}", headers={"Authorization": "Bearer " + state["token"]})
        with urllib.request.urlopen(req, context=ssl_context(), timeout=60) as r, open(path + ".part", "wb") as f:
            shutil.copyfileobj(r, f, 1 << 20)
        os.replace(path + ".part", path)
    with open(path, "rb") as f:  # also when kept from before: this folder is not private to the agent
        ok = hashlib.file_digest(f, "sha256").hexdigest() == sha
    if not ok:
        os.remove(path)
        raise ValueError("o vídeo baixado não confere")
    return path


def video_job(m):
    for wait in (5, 15, 30, 0):
        try:
            with video_lock:
                m["videoFile"] = fetch_video(m["video"])
            break
        except Exception as e:
            print("vídeo do alerta:", e)
            err = str(e)
            time.sleep(wait)
    else:  # the notice still shows, with the text only
        link.send({"type": "alert_error", "id": m["id"], "round": m.get("round"), "error": f"vídeo não baixou: {err}"})
    ui.put(m)


def win_user():
    return winservice.console_user() if WIN else os.environ.get("USER", "")


class AlertWin:
    """Full-screen 16:9 notice. Forced mode can't be closed or covered: "Confirmar ciência" unlocks after minSeconds
    and a ticked box. Review mode (reopened from the Alertas page) just has a close button."""

    def __init__(self, root, m, done=None):
        self.m, self.done, self.left, self.shown, self.review = m, done, int(m.get("minSeconds") or 0), time.time(), bool(m.get("review"))
        w = self.win = tk.Toplevel(root)
        w.title(m["title"])
        w.configure(bg="#05041a")
        sw, sh = w.winfo_screenwidth(), w.winfo_screenheight()
        w.geometry(f"{sw}x{sh}+0+0")
        w.attributes("-fullscreen", True)
        w.attributes("-topmost", True)
        w.protocol("WM_DELETE_WINDOW", self.close if self.review else lambda: None)  # forced: Alt+F4 does nothing
        if self.review:
            w.bind("<Escape>", lambda e: self.close())
        self.photo = self.player = None
        if m.get("videoFile"):
            self.screen = tk.Label(w, bg="#05041a", bd=0)
            self.screen.place(relx=.5, rely=.5, anchor="center")
            self.player = MediaPlayer(m["videoFile"])
            w.bind("<Destroy>", lambda e: e.widget is w and self.player.close_player())  # whoever closes it, the sound stops
        elif m.get("image"):
            try:
                im = Image.open(io.BytesIO(base64.b64decode(m["image"]))).convert("RGB")
                k = min(sw / im.width, sh / im.height)  # whole image on screen; a 16:9 image fills a 16:9 screen edge to edge
                self.photo = ImageTk.PhotoImage(im.resize((max(1, int(im.width * k)), max(1, int(im.height * k))), Image.LANCZOS))
                tk.Label(w, image=self.photo, bg="#05041a", bd=0).place(relx=.5, rely=.5, anchor="center")
            except Exception as e:
                print("imagem do alerta:", e)
        media = self.photo or self.player
        if media:  # compact panel in the corner so the image or video keeps the screen
            box = tk.Frame(w, bg=CARD, padx=px(20), pady=px(16), highlightthickness=1, highlightbackground=LILAC)
            box.place(relx=1, rely=1, x=-px(24), y=-px(24), anchor="se", width=min(px(420), sw - px(48)))
            wrap, tsize, body = px(380), 14, 10
        else:  # text only: the whole screen is the slide
            box = tk.Frame(w, bg="#05041a")
            box.place(relx=.5, rely=.5, anchor="center", width=min(px(1100), sw - px(80)))
            wrap, tsize, body = min(px(1100), sw - px(80)), 30, 15
        bg = box["bg"]
        tk.Label(box, text="⚠  COMUNICADO" + ("  ·  já confirmado" if self.review and m.get("ackedAt") else ""), bg=bg, fg=BAD if not self.review else MUTED,
                 font=(FONT, 9, "bold")).pack(anchor="w")
        tk.Label(box, text=m["title"], bg=bg, fg=TXT, font=(FONT, tsize, "bold"), wraplength=wrap, justify="left").pack(anchor="w", pady=(4, 2))
        tk.Label(box, text=f"Enviado por {m.get('by', 'Suporte')} · {when(m.get('at'))}", bg=bg, fg=MUTED, font=(FONT, 9)).pack(anchor="w", pady=(0, 10))
        if m.get("text"):
            lines = min(max(m["text"].count("\n") + len(m["text"]) * body // (wrap // 7 * 10) + 1, 1), 8 if media else 14)
            t = tk.Text(box, height=lines, wrap="word", font=(FONT, body), bg=bg, fg=TXT, relief="flat", highlightthickness=0, cursor="arrow")
            t.insert("1.0", m["text"])
            t.config(state="disabled")
            t.pack(fill="x", pady=(0, 12))
        self.ok_var = tk.BooleanVar(value=self.review)
        if not self.review:
            tk.Checkbutton(box, text="Li e estou ciente deste comunicado", variable=self.ok_var, command=self.refresh, bg=bg, fg=TXT,
                           activebackground=bg, activeforeground=TXT, selectcolor=bg, font=(FONT, 10)).pack(anchor="w")
        self.btn = tk.Button(box, text="Fechar" if self.review else "", command=self.confirm, bg=LILAC, fg="white", disabledforeground="#e8e4ff",
                             activebackground=SIDE, activeforeground="white", relief="flat", font=(FONT, 11, "bold"), padx=px(18), pady=px(8), cursor="hand2")
        self.btn.pack(anchor="e", pady=(10, 0))
        self.again = tk.Button(box, text="Ver de novo", command=self.replay, bg=bg, fg=TXT, activebackground=bg, activeforeground=TXT, relief="flat",
                               font=(FONT, 10), cursor="hand2")  # appears when the video ends
        if self.player:
            self.tick()
        if not self.review:
            self.countdown()
            self.keep_on_top()

    def tick(self):
        if not self.win.winfo_exists():
            return
        frame, val = self.player.get_frame()  # val: seconds until the next frame, or "eof"
        if frame:
            im = frame[0]
            w, h = im.get_size()
            if not self.photo:  # whole video on screen, scaled by the player from the next frames on
                k = min(self.win.winfo_screenwidth() / w, self.win.winfo_screenheight() / h)
                self.size = max(1, int(w * k)), max(1, int(h * k))
                self.player.set_size(*self.size)
            pic = Image.frombuffer("RGB", (w, h), bytes(im.to_bytearray()[0]), "raw", "RGB", im.get_linesizes()[0], 1)
            pic = pic if pic.size == self.size else pic.resize(self.size)
            if self.photo:
                self.photo.paste(pic)
            else:
                self.photo = ImageTk.PhotoImage(pic)
                self.screen.config(image=self.photo)
        elif not self.photo and (val == "eof" or time.time() - self.shown > 15):  # the text stays and can be confirmed
            return link.send({"type": "alert_error", "id": self.m["id"], "round": self.m.get("round"), "error": "não foi possível reproduzir o vídeo"})
        if val == "eof":
            return self.again.pack(anchor="w", before=self.btn)
        self.win.after(max(int(val * 1000), 1) if frame else 10, self.tick)

    def replay(self):
        self.again.pack_forget()
        self.player.close_player()  # seeking back would still report "eof" for a moment
        self.player = MediaPlayer(self.m["videoFile"])
        self.player.set_size(*self.size)
        self.tick()

    def countdown(self):
        self.refresh()
        if self.left > 0:
            self.left -= 1
            self.win.after(1000, self.countdown)

    def refresh(self):
        if self.left > 0:
            self.btn.config(text=f"Leia com atenção… {self.left}s", state="disabled")
        else:
            self.btn.config(text="Confirmar ciência", state="normal" if self.ok_var.get() else "disabled")

    def keep_on_top(self):  # other apps can't cover it while it waits
        if self.win.winfo_exists():
            self.win.lift()
            self.win.attributes("-topmost", True)
            self.win.after(1500, self.keep_on_top)

    def close(self):
        self.win.destroy()

    def confirm(self):
        if self.review:
            return self.close()
        if self.left <= 0 and self.ok_var.get():
            self.done(self.m, int(time.time() - self.shown))
            self.win.destroy()


def winusers_job(m):
    try:
        reply = {"ok": True, "data": winusers.run(m.get("op"), m.get("args") or {})}
    except Exception as e:
        reply = {"ok": False, "error": str(e)}
    link.send({"type": "winusers_result", "reqId": m.get("reqId"), **reply})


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
    return {"type": "hello", "role": "agent", "token": state.get("token"), "enrollKey": CFG.get("enrollKey"), "info": machine_info(),
            "features": ["winusers", "alerts", "videos"]}  # the server tells the panel which agents are too old for these


# ---------------- UI ----------------
class App:
    STATUS = {"aberto": "Aberto", "em_atendimento": "Em atendimento", "fechado": "Fechado"}

    def __init__(self, root):
        self.root, self.tickets, self.sel, self._last = root, [], None, []
        self.alert_q, self.alert_open, self.acked, self.alert_list = [], None, {}, []  # acked: (id, round) -> ack, resent if the server re-sends
        self.canceled = set()  # canceled alerts whose video may still be downloading
        root.title("UpDown Suporte")
        root.geometry(f"{px(900)}x{px(620)}")
        root.minsize(px(520), px(480))
        sh = self.shell = Shell(root, "suporte remoto")
        self.pill = StatusPill(sh.footer, bg=SIDE, side="left")
        self.pill.set("Conectando…", "warn")
        # the user cannot quit: closing hides the window to the tray icon (the service restarts the app if it dies anyway)
        root.protocol("WM_DELETE_WINDOW", self.hide)
        self.tray = None
        if WIN:
            self.tray = winservice.tray(lambda: ui.put({"type": "_show"}), asset("icon.ico"))
            root.withdraw()  # starts with Windows straight to the tray
            root.after(20000, lambda: self.tray.is_set() or self.show())  # no tray icon came up: never leave the app unreachable
        sh.on_select = lambda key: sh.badge(key, "")  # opening a page clears its unread dot

        # red strip while a technician is connected, with the stop button always in reach
        self.banner = ttk.Frame(sh.top, style="Alert.TFrame", padding=(4, 2))
        self.banner_text = tk.Label(self.banner, bg=BAD, fg="white", font=(FONT, 10, "bold"), anchor="w")
        self.banner_text.pack(side="left", padx=14, pady=8, fill="x", expand=True)
        # packed before the text so a narrow window shrinks the text, never the button
        stop = ttk.Button(self.banner, text="Encerrar acesso", style="C.Ghost.TButton", command=self.stop_session)
        stop.pack(side="right", padx=6, pady=6, before=self.banner_text)
        self.banner.bind("<Configure>", lambda e: self.banner_text.config(wraplength=max(120, e.width - stop.winfo_width() - 50), justify="left"))

        # --- Início ---
        home, _ = sh.page("home", "Início", "home", "Este computador conta com suporte remoto.")
        sh.pages["home"]["title"] = "Olá!"
        tiles = tk.Frame(home, bg=BG)
        tiles.pack(fill="x")
        self.tiles = [tile(tiles, "chat", "Falar com o suporte", "Converse agora com a equipe pelo chat.", lambda: sh.select("chat")),
                      tile(tiles, "ticket", "Abrir chamado", "Registre um problema; você é avisado quando responderem.", self.new_ticket, LILAC)]
        grid = tk.Frame(home, bg=BG)
        grid.pack(fill="x", pady=(16, 0))
        self.vars, self.cells, self.values = {}, [], []
        for key, label in (("pc", "Computador"), ("user", "Usuário"), ("mid", "ID da máquina"), ("status", "Conexão")):
            cell = card(grid)
            cell.outer.pack_forget()
            tk.Label(cell, text=label.upper(), bg=CARD, fg=MUTED, font=(FONT, 8, "bold")).pack(anchor="w", padx=14, pady=(12, 0))
            self.vars[key] = tk.StringVar(value="—")
            tk.Label(cell, textvariable=self.vars[key], bg=CARD, fg=TXT, font=(FONT, 11), anchor="w", justify="left").pack(fill="x", padx=14, pady=(2, 12))
            self.cells.append(cell.outer)
            self.values.append(cell.pack_slaves()[-1])
        for i, c in enumerate(self.cells):
            c.grid(row=i // 2, column=i % 2, sticky="nsew", padx=(0, 12) if i % 2 == 0 else 0, pady=(0, 12))
        grid.columnconfigure((0, 1), weight=1, uniform="c")
        self.vars["pc"].set(socket.gethostname())
        self.vars["mid"].set(state.get("machineId", "—"))
        self.vars["status"].set("Conectando…")
        self.layout = None
        sh.on_resize.append(self.relayout)

        # --- Chat ---
        chat, _ = sh.page("chat", "Chat", "chat", "Escreva para a equipe de suporte — respondemos por aqui.")
        self.chat_view = ChatView(chat, "Nenhuma mensagem ainda. Diga olá!")
        self.chat_view.pack(fill="both", expand=True)
        self.chat_in = entry_row(chat, self.send_chat)

        # --- Chamados ---
        tk_, acts = sh.page("ticket", "Chamados", "ticket", "Acompanhe seus chamados e responda à equipe.")
        ttk.Button(acts, text="+ Novo chamado", style="Accent.TButton", command=self.new_ticket).pack(side="right")
        # phone-style: the list fills the page; opening a ticket shows only its conversation, with a back button
        self.t_list, self.t_detail = tk.Frame(tk_, bg=BG), tk.Frame(tk_, bg=BG)
        self.t_list.pack(fill="both", expand=True)
        lst = card(self.t_list, fill="both", expand=True)
        self.tlist = ttk.Treeview(lst, columns=("n", "t", "s"), show="headings", height=4, selectmode="browse")
        for c, t, w, st in (("n", "#", 60, False), ("t", "Assunto", 300, True), ("s", "Status", 140, False)):
            self.tlist.heading(c, text=t, anchor="w")
            self.tlist.column(c, width=w, minwidth=50, stretch=st, anchor="w")
        self.tlist.pack(fill="both", expand=True)
        self.tlist.bind("<<TreeviewSelect>>", lambda e: self.show_ticket())
        self.tlist.bind("<ButtonRelease-1>", lambda e: self.tlist.identify_row(e.y) and self.ticket_detail(True))
        self.tlist.bind("<Return>", lambda e: self.ticket_detail(True))
        head = tk.Frame(self.t_detail, bg=BG)
        head.pack(fill="x", pady=(0, 10))
        ttk.Button(head, text="‹  Chamados", style="Ghost.TButton", command=lambda: self.ticket_detail(False)).pack(side="left")
        self.t_head = tk.Label(head, bg=BG, fg=TXT, font=(FONT, 11, "bold"), anchor="w")
        self.t_head.pack(side="left", fill="x", expand=True, padx=(12, 0))
        head.bind("<Configure>", lambda e: self.t_head.config(wraplength=max(120, e.width - px(150)), justify="left"))
        self.t_in = entry_row(self.t_detail, self.reply_ticket, "Responder")
        self.t_in.master.pack(side="bottom")  # the reply box never gets squeezed out
        self.tview = ChatView(self.t_detail, "Nenhuma mensagem neste chamado ainda.")
        self.tview.pack(fill="both", expand=True)
        # --- Alertas: every notice this PC received, to read again ---
        al, _ = sh.page("alerts", "Alertas", "bell", "Comunicados que você recebeu. Clique para ver de novo.")
        lst = card(al, fill="both", expand=True)
        self.alist = ttk.Treeview(lst, columns=("d", "t", "s"), show="headings", height=4, selectmode="browse")
        for c, t, w, st in (("d", "Data", 130, False), ("t", "Comunicado", 300, True), ("s", "Situação", 170, False)):
            self.alist.heading(c, text=t, anchor="w")
            self.alist.column(c, width=w, minwidth=60, stretch=st, anchor="w")
        self.alist.pack(fill="both", expand=True)
        self.alist.bind("<ButtonRelease-1>", lambda e: self.view_alert(self.alist.identify_row(e.y)))
        self.alist.bind("<Return>", lambda e: self.view_alert(self.alist.focus()))
        sh.select("home")

        root.after(50, self.pump)

    def relayout(self, width):
        """Action tiles side by side when there is room, stacked when narrow; info cards always 2 columns."""
        cw, wide = width - 52, width >= 700  # 52 = page padding
        self.pill.compact(self.root.winfo_width() < px(Shell.COMPACT))
        for t in self.tiles:
            t.wrap.config(wraplength=max(140, (cw - 12) // 2 - 90 if wide else cw - 90))
        for v in self.values:
            v.config(wraplength=max(120, (cw - 12) // 2 - 30))
        if wide == self.layout:
            return
        self.layout = wide
        box = self.tiles[0].master
        for i, t in enumerate(self.tiles):
            t.grid(row=0 if wide else i, column=i if wide else 0, sticky="nsew", padx=(0, 12) if wide and i == 0 else 0, pady=0 if wide else (0, 10))
        box.columnconfigure(0, weight=1, uniform="t")
        box.columnconfigure(1, weight=1 if wide else 0, uniform="t" if wide else "")

    def hide(self):
        self.root.withdraw() if self.tray and self.tray.is_set() else self.root.iconify()

    def ticket_detail(self, on):
        if on and not self.current():
            return
        (self.t_list if on else self.t_detail).pack_forget()
        (self.t_detail if on else self.t_list).pack(fill="both", expand=True)
        self.show_ticket()

    def show(self):
        self.root.deiconify()
        win11(self.root)
        self.root.lift()
        self.root.focus_force()

    def alert(self, key):
        # never pop the window up by itself: it only opens when the user clicks the tray icon
        if self.shell.current != key:
            self.shell.badge(key, "●")  # unread marker until the page is opened

    def pump(self):
        while not ui.empty():
            try:
                self.handle(ui.get())
            except Exception as e:  # one bad message must not stop the UI loop for good
                print("ui:", e)
        self.root.after(50, self.pump)

    def chat_line(self, c):
        mine = c.get("side") == "user"
        self.chat_view.add("Você" if mine else c["from"], c["text"], when(c.get("at")), "me" if mine else "them")

    def handle(self, m):
        t = m.get("type")
        if t == "_show":
            self.show()
        elif t == "_connected":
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
            self.shell.pages["home"]["title"] = f"Olá, {u['name'].split()[0]}!" if u else "Olá!"
            if self.shell.current == "home":
                self.shell.select("home")
            self.tickets = m.get("tickets", [])
            self.render_tickets()
            self.render_alerts(m.get("alerts", []))
        elif t == "chat":
            self.chat_line(m)
            if m.get("side") == "admin":
                self.alert("chat")
        elif t == "session_start":
            self.set_session(m.get("admin"))
        elif t == "session_stop":
            self.set_session(None)
        elif t == "alert":
            self.show_alert(m)
        elif t == "alert_cancel":
            self.canceled.add(m["id"])
            self.alert_q = [x for x in self.alert_q if x["id"] != m["id"]]
            if self.alert_open and self.alert_open.m["id"] == m["id"]:
                self.alert_open.win.destroy()
                self.next_alert()
        elif t == "file_saved":
            messagebox.showinfo("UpDown Suporte", f"{m.get('from')} enviou um arquivo para você:\n\n{m['path']}")

    def show_alert(self, m):
        if m["id"] in self.canceled:
            return
        if m.get("review"):  # reopened from the Alertas page; a forced alert keeps the screen
            if not (self.alert_open and self.alert_open.win.winfo_exists()):
                m["ackedAt"] = next((a.get("ackedAt") for a in self.alert_list if a["id"] == m["id"]), None)
                self.alert_open = AlertWin(self.root, m)
            return
        key = (m["id"], m.get("round"))
        if key in self.acked:  # confirmed while the link was down: the server never got it
            return link.send(self.acked[key])
        if self.alert_open and self.alert_open.m["id"] == m["id"] and not self.alert_open.review:
            self.alert_open.m["round"] = m.get("round")  # a newer firing of the open alert: one confirmation covers it
            return
        self.alert_q = [x for x in self.alert_q if x["id"] != m["id"]] + [m]  # also: the server re-sends on every reconnect
        self.next_alert()

    def next_alert(self):
        if self.alert_open and self.alert_open.win.winfo_exists():
            if not self.alert_open.review:
                return  # one at a time
            self.alert_open.close()
        self.alert_open = None
        if self.alert_q:
            m = self.alert_q.pop(0)
            try:
                self.alert_open = AlertWin(self.root, m, self.alert_done)
            except Exception as e:  # tell the panel instead of failing silently
                link.send({"type": "alert_error", "id": m["id"], "error": str(e)})
                self.root.after(50, self.next_alert)

    def alert_done(self, m, seconds):
        key = (m["id"], m.get("round"))
        self.acked[key] = {"type": "alert_ack", "id": m["id"], "round": m.get("round"), "winUser": win_user(), "seconds": seconds}
        link.send(self.acked[key])
        self.root.after(50, self.next_alert)

    def render_alerts(self, alerts):
        if self.alert_list and {a["id"] for a in alerts} - {a["id"] for a in self.alert_list}:
            self.alert("alerts")
        self.alert_list = alerts
        self.alist.delete(*self.alist.get_children())
        for a in alerts:
            self.alist.insert("", "end", iid=a["id"], values=(when(a["at"]), a["title"], f"Ciente · {when(a['ackedAt'])}" if a.get("ackedAt") else "Pendente"))
        stripe(self.alist)

    def view_alert(self, aid):
        if aid and not link.send({"type": "alert_view", "id": aid}):
            messagebox.showinfo("UpDown Suporte", "Sem conexão com o servidor agora. Tente de novo em instantes.")

    def set_session(self, admin):
        if admin:
            self.banner_text.config(text=f"●  {admin} está acessando este computador")
            self.banner.pack(fill="x", padx=26, pady=(16, 0))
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
        win11(win)
        win.configure(bg=CARD)
        win.transient(self.root)
        win.resizable(False, False)
        body = ttk.Frame(win, style="Card.TFrame", padding=20)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="Abrir chamado", style="Title.TLabel").pack(anchor="w")
        ttk.Label(body, text="Conte o que está acontecendo. A equipe responde aqui no app.", style="CardMuted.TLabel").pack(anchor="w", pady=(2, 14))
        ttk.Label(body, text="Assunto", style="Card.TLabel", font=("Segoe UI", 9, "bold")).pack(anchor="w")
        title = ttk.Entry(body, width=52, style="C.TEntry")
        title.pack(fill="x", pady=(3, 10))
        ttk.Label(body, text="Descrição", style="Card.TLabel", font=("Segoe UI", 9, "bold")).pack(anchor="w")
        box = ttk.Frame(body, style="C.Soft.TFrame", padding=6)
        box.pack(fill="x", pady=(3, 6))
        desc = tk.Text(box, height=6, width=52, wrap="word", font=(FONT, 10), relief="flat", highlightthickness=0, bg=SOFT, fg=TXT, padx=6, pady=4)
        desc.pack(fill="x")
        err = ttk.Label(body, text="", style="Card.TLabel", foreground=BAD)
        err.pack(anchor="w")

        def ok(_=None):
            if not title.get().strip():
                return err.config(text="Informe o assunto.")
            if not link.send({"type": "ticket_new", "title": title.get().strip(), "text": desc.get("1.0", "end").strip()}):
                return err.config(text="Sem conexão com o servidor. Tente novamente em instantes.")
            win.destroy()
            self.shell.select("ticket")

        btns = ttk.Frame(body, style="Card.TFrame")
        btns.pack(fill="x", pady=(10, 0))
        ttk.Button(btns, text="Abrir chamado", style="C.Accent.TButton", command=ok).pack(side="right")
        ttk.Button(btns, text="Cancelar", style="C.Ghost.TButton", command=win.destroy).pack(side="right", padx=8)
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
            self.alert("ticket")
        new = [t["id"] for t in self.tickets if t["id"] not in old]
        if self._last and new:
            self.sel = new[-1]  # the ticket the user just opened
            self.root.after_idle(lambda: self.ticket_detail(True))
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
        self.t_head.config(text=f"#{t['number']}  {t['title']}  ·  {self.STATUS.get(t['status'], t['status'])}" if t else "")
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
                messagebox.showinfo("UpDown Suporte", "Suporte remoto instalado e ativo.\nO ícone do UpDown Suporte aparece ao lado do relógio, na bandeja do Windows.")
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
