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
NAVY, DEEP, BLUE, CYAN, LILAC, BG = "#1b0688", "#01017a", "#2100cf", "#00bff2", "#c16ffd", "#f5f4fb"


def asset(name):
    # PyInstaller --onefile unpacks --add-data files under sys._MEIPASS
    return os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))), "assets", name)


def brand(root, subtitle):
    """Icon, ttk colors and the 'updown' header bar for a Tk root window."""
    import tkinter as tk
    from tkinter import ttk

    try:
        root.winfo_toplevel().iconphoto(True, tk.PhotoImage(file=asset("icon.png")))
    except tk.TclError:
        pass  # icon is cosmetic; never block startup on it
    root.configure(bg=BG)
    st = ttk.Style(root)
    st.theme_use("clam")
    st.configure(".", background=BG, foreground="#120b3d", fieldbackground="white", font=("Segoe UI", 10))
    st.configure("TButton", background=BLUE, foreground="white", borderwidth=0, padding=(10, 5))
    st.map("TButton", background=[("active", NAVY), ("pressed", DEEP)])
    st.configure("TNotebook", background=BG, borderwidth=0)
    st.configure("TNotebook.Tab", background="#e4e1f2", foreground=NAVY, padding=(14, 6))
    st.map("TNotebook.Tab", background=[("selected", NAVY)], foreground=[("selected", "white")])
    st.configure("Treeview", rowheight=26)
    st.configure("Treeview.Heading", background=NAVY, foreground="white", relief="flat")
    st.map("Treeview", background=[("selected", BLUE)])
    st.configure("TCheckbutton", background=BG)

    bar = tk.Frame(root, bg=NAVY, height=48)
    bar.pack(fill="x", side="top")
    font = ("Segoe UI", 18, "bold")
    tk.Label(bar, text="up", fg=CYAN, bg=NAVY, font=font, padx=0, bd=0).pack(side="left", padx=(14, 0), pady=6)
    tk.Label(bar, text="down", fg="white", bg=NAVY, font=font, padx=0, bd=0).pack(side="left")
    tk.Label(bar, text=subtitle, fg=LILAC, bg=NAVY, font=("Segoe UI", 10)).pack(side="left", padx=8, pady=(10, 0))
    return bar
