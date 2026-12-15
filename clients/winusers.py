"""Local Windows accounts of this PC, managed from the panel's Diretório page.

The agent runs as SYSTEM, so the NetUser* APIs work without a prompt. run(op, args) is the single entry point;
every change answers with the fresh account list so the panel redraws in one round trip.
"""
import re
import subprocess
import sys

ADMINS, USERS = "S-1-5-32-544", "S-1-5-32-545"  # well-known SIDs: group names are localized ("Administradores")
UF_SCRIPT, UF_ACCOUNTDISABLE, UF_LOCKOUT, UF_NORMAL_ACCOUNT, UF_DONT_EXPIRE_PASSWD = 0x1, 0x2, 0x10, 0x200, 0x10000
BAD_CHARS = re.compile(r'["/\\\[\]:;|=,+*?<>@]')
ERRORS = {2224: "Já existe uma conta com esse nome.", 2221: "Conta não encontrada.", 1378: None,
          2245: "A senha não atende à política do Windows (tamanho/complexidade/histórico)."}


def valid_name(name):
    """Windows rules for a local account name: 1-20 chars, none of "/\\[]:;|=,+*?<>@, not only dots/spaces."""
    name = (name or "").strip()
    if not name or len(name) > 20 or BAD_CHARS.search(name) or not name.strip(". "):
        raise ValueError("Nome de conta inválido (até 20 caracteres, sem \" / \\ [ ] : ; | = , + * ? < > @).")
    return name


def _group(sid):
    import win32security
    return win32security.LookupAccountSid(None, win32security.ConvertStringSidToSid(sid))[0]


def _members(sid):
    import win32net
    out, h = set(), 0
    while True:
        items, _, h = win32net.NetLocalGroupGetMembers(None, _group(sid), 1, h)
        out |= {i["name"].lower() for i in items}
        if not h:
            return out


def list_users():
    import win32net
    import win32netcon
    admins, users, h = _members(ADMINS), [], 0
    while True:
        items, _, h = win32net.NetUserEnum(None, 3, win32netcon.FILTER_NORMAL_ACCOUNT, h)
        for u in items:
            f = u["flags"]
            users.append({"name": u["name"], "fullName": u.get("full_name") or "", "comment": u.get("comment") or "",
                          "disabled": bool(f & UF_ACCOUNTDISABLE), "locked": bool(f & UF_LOCKOUT), "admin": u["name"].lower() in admins,
                          "builtin": u.get("user_id", 1000) < 1000, "lastLogon": u.get("last_logon") or 0,
                          "mustChange": bool(u.get("password_expired")), "pwdNeverExpires": bool(f & UF_DONT_EXPIRE_PASSWD)})
        if not h:
            return sorted(users, key=lambda u: (u["builtin"], u["name"].lower()))


def _flags(name, set_=0, clear=0):
    import win32net
    f = win32net.NetUserGetInfo(None, name, 1)["flags"]
    win32net.NetUserSetInfo(None, name, 1008, {"flags": (f | set_) & ~clear})


def _add(sid, name):
    import win32net
    import pywintypes
    try:
        win32net.NetLocalGroupAddMembers(None, _group(sid), 3, [{"domainandname": name}])
    except pywintypes.error as e:
        if e.winerror != 1378:  # already a member
            raise


def _must_change(name):
    # no NetUser level sets only this flag; net.exe switches are not localized
    r = subprocess.run(["net", "user", name, "/logonpasswordchg:yes"], capture_output=True, creationflags=0x08000000)
    if r.returncode:
        raise RuntimeError("Não foi possível exigir a troca de senha no próximo logon.")


def keeps_an_admin(users, name):
    """True when some other enabled admin account remains, so the PC is never left without one."""
    return any(u["admin"] and not u["disabled"] and u["name"].lower() != name.lower() for u in users)


def run(op, a):
    if sys.platform != "win32":
        raise RuntimeError("Disponível só em máquinas Windows.")
    import win32net
    import win32netcon
    import pywintypes
    try:
        if op == "list":
            return list_users()
        name = valid_name(a.get("name"))
        if op in ("disable", "delete") or (op == "admin" and not a.get("on")):
            if not keeps_an_admin(list_users(), name):
                raise RuntimeError("Esta é a única conta de administrador ativa deste computador. Crie ou ative outra antes.")
        if op == "create":
            win32net.NetUserAdd(None, 1, {"name": name, "password": a.get("password") or "", "priv": win32netcon.USER_PRIV_USER,
                                          "flags": UF_SCRIPT | UF_NORMAL_ACCOUNT, "comment": "Criada pelo UpDown Suporte"})
            try:
                if a.get("fullName"):
                    win32net.NetUserSetInfo(None, name, 1011, {"full_name": a["fullName"]})
                _add(USERS, name)  # without it the account is left off the Windows sign-in screen
                if a.get("admin"):
                    _add(ADMINS, name)
                if a.get("mustChange"):
                    _must_change(name)
            except Exception as e:  # the account exists: say so, or the panel reads it as "nothing happened"
                msg = ERRORS.get(getattr(e, "winerror", 0)) or getattr(e, "strerror", None) or str(e)
                raise RuntimeError(f"Conta criada, mas a configuração ficou incompleta: {msg}") from None
        elif op == "password":
            win32net.NetUserSetInfo(None, name, 1003, {"password": a.get("password") or ""})
            _flags(name, clear=UF_LOCKOUT)
            if a.get("mustChange"):
                _must_change(name)
        elif op == "enable":
            _flags(name, clear=UF_ACCOUNTDISABLE | UF_LOCKOUT)
        elif op == "disable":
            _flags(name, set_=UF_ACCOUNTDISABLE)
        elif op == "unlock":
            _flags(name, clear=UF_LOCKOUT)
        elif op == "admin":
            if a.get("on"):
                _add(ADMINS, name)
            else:
                win32net.NetLocalGroupDelMembers(None, _group(ADMINS), [name])
                _add(USERS, name)  # stays a normal user, still able to log on
        elif op == "delete":
            win32net.NetUserDel(None, name)
        else:
            raise RuntimeError("Operação inválida.")
        return list_users()
    except pywintypes.error as e:
        raise RuntimeError(ERRORS.get(e.winerror) or e.strerror) from None


if __name__ == "__main__":  # self-check of the pure parts
    assert valid_name(" joao.silva ") == "joao.silva"
    for bad in ("", "a" * 21, "jo/ao", "...", "a@b"):
        try:
            valid_name(bad)
            raise AssertionError(bad)
        except ValueError:
            pass
    us = [{"name": "Admin", "admin": True, "disabled": False}, {"name": "ti", "admin": True, "disabled": True}]
    assert not keeps_an_admin(us, "admin") and keeps_an_admin(us + [{"name": "x", "admin": True, "disabled": False}], "admin")
    print("ok")
