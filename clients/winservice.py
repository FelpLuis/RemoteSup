"""Windows-only: the agent's service side.

The service runs as SYSTEM in session 0, which cannot see or touch the user's screen. So it keeps one copy of
the agent (`--session`) running inside the active console session, with its own SYSTEM token. That copy can then
follow the input desktop to the logon screen and UAC prompts, which a normal user process can't.
"""
import subprocess
import sys
import threading

import servicemanager
import win32api
import win32con
import win32event
import win32process
import win32security
import win32service
import win32serviceutil
import win32ts

NAME = "UpDownSuporte"
NO_WINDOW = 0x08000000


def console_user():
    try:
        sid = win32ts.WTSGetActiveConsoleSessionId()
        return win32ts.WTSQuerySessionInformation(None, sid, win32ts.WTSUserName) or "(ninguém logado)"
    except Exception:
        return ""


_tls = threading.local()


def follow_input_desktop():
    """Attach the calling thread to the desktop that currently receives input. True if it switched."""
    try:
        desk = win32service.OpenInputDesktop(0, False, win32con.MAXIMUM_ALLOWED)
        name = win32service.GetUserObjectInformation(desk, win32con.UOI_NAME)
        if getattr(_tls, "name", None) == name:
            desk.CloseDesktop()
            return False
        desk.SetThreadDesktop()
        _tls.name, _tls.desk = name, desk  # keep the handle open while the thread uses it
        return True
    except Exception:  # not SYSTEM, or thread owns windows: stay where we are
        return False


def launch_in_session(session):
    tok = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.MAXIMUM_ALLOWED)
    dup = win32security.DuplicateTokenEx(tok, win32security.SecurityImpersonation, win32con.MAXIMUM_ALLOWED,
                                         win32security.TokenPrimary)
    win32security.SetTokenInformation(dup, win32security.TokenSessionId, session)
    si = win32process.STARTUPINFO()
    si.lpDesktop = "winsta0\\default"
    hp, ht, _, _ = win32process.CreateProcessAsUser(dup, None, f'"{sys.executable}" --session', None, None, False,
                                                    0, None, None, si)
    ht.Close()
    return hp


class AgentService(win32serviceutil.ServiceFramework):
    _svc_name_ = NAME
    _svc_display_name_ = "UpDown Suporte"

    def __init__(self, args):
        super().__init__(args)
        self.stop_ev = win32event.CreateEvent(None, True, False, None)

    def SvcStop(self):
        self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
        win32event.SetEvent(self.stop_ev)

    def SvcDoRun(self):
        proc, session = None, None
        while True:
            try:
                active = win32ts.WTSGetActiveConsoleSessionId()
                alive = proc is not None and win32process.GetExitCodeProcess(proc) == 259  # STILL_ACTIVE
                if alive and active != session:  # user switched/logged off: move to the new console session
                    win32process.TerminateProcess(proc, 0)
                    alive = False
                if not alive and active != 0xFFFFFFFF:
                    proc, session = launch_in_session(active), active
            except Exception as e:
                servicemanager.LogErrorMsg(f"UpDown Suporte: {e}")
            if win32event.WaitForSingleObject(self.stop_ev, 3000) == win32event.WAIT_OBJECT_0:
                break
        if proc is not None:
            try:
                win32process.TerminateProcess(proc, 0)
            except Exception:
                pass


def run_service():
    servicemanager.Initialize()
    servicemanager.PrepareToHostSingle(AgentService)
    servicemanager.StartServiceCtrlDispatcher()


def sc(*args):
    return subprocess.run(["sc", *args], capture_output=True, text=True, creationflags=NO_WINDOW)


def install():
    """Create (or repoint) the auto-start service at this exe, restart it on crashes, and start it."""
    bin_path = f'"{sys.executable}" --service'
    if sc("query", NAME).returncode == 0:
        sc("stop", NAME)
        sc("config", NAME, "binPath=", bin_path, "start=", "auto")
    else:
        r = sc("create", NAME, "binPath=", bin_path, "start=", "auto", "DisplayName=", "UpDown Suporte")
        if r.returncode != 0:
            raise RuntimeError(r.stdout or r.stderr)
    sc("description", NAME, "Mantém o suporte remoto UpDown conectado e abre o agente na sessão do usuário.")
    sc("failure", NAME, "reset=", "86400", "actions=", "restart/5000/restart/5000/restart/5000")
    for _ in range(10):  # a stop just issued may still be pending
        res = sc("start", NAME)
        if res.returncode == 0 or "1056" in res.stdout:  # 1056: already running
            break
        win32api.Sleep(1000)


def restart():
    """Restart the service from a detached cmd, so the new exe runs (the service kills this session app while stopping)."""
    subprocess.Popen(f"cmd /c net stop {NAME} & net start {NAME}", creationflags=0x00000008 | 0x00000200)  # DETACHED_PROCESS | NEW_PROCESS_GROUP


def is_running():
    return "RUNNING" in sc("query", NAME).stdout


def uninstall():
    sc("stop", NAME)
    return sc("delete", NAME).returncode == 0


def single_instance():
    """False if another agent already runs on this machine (any session)."""
    global _mutex
    try:
        _mutex = win32event.CreateMutex(None, False, "Global\\UpDownSuporteAgent")
    except Exception:  # access denied: it exists and belongs to the SYSTEM-run agent
        return False
    return win32api.GetLastError() != 183  # ERROR_ALREADY_EXISTS
