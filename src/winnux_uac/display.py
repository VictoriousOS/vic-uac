"""Connect the prompt process (running as the unprivileged 'winnux-uac' system user)
to the user's real display without trusting anything the user's processes tell us.

Wayland: the daemon (root) connects to the compositor socket itself, checks the
listening process is a root-owned system binary, and hands the connected fd to the
prompt via WAYLAND_SOCKET.

X11: the display comes from logind; the authorization cookie is read from the real X
server's -auth file (read with the X server's own uid) and copied to a private file.
"""

import os
import pwd
import secrets
import shutil
import socket
import stat
import subprocess

from . import RUN_DIR, DIALOG_USER, DIALOG_HOME
from . import system


class DisplayError(Exception):
    pass


class PreparedDisplay:
    def __init__(self):
        self.env = {}
        self.pass_fds = []
        self._close = []
        self._remove = []

    def cleanup(self):
        for s in self._close:
            try:
                s.close()
            except OSError:
                pass
        for p in self._remove:
            shutil.rmtree(p, ignore_errors=True) if os.path.isdir(p) else _unlink(p)


def _unlink(p):
    try:
        os.unlink(p)
    except OSError:
        pass


def dialog_account():
    pw = pwd.getpwnam(DIALOG_USER)
    return pw.pw_uid, pw.pw_gid


def _private_dir(uid, gid):
    path = os.path.join(RUN_DIR, "prompt-" + secrets.token_hex(8))
    os.mkdir(path, 0o700)
    os.chown(path, uid, gid)
    return path


def _find_wayland_socket(user_uid):
    rt = "/run/user/%d" % user_uid
    try:
        names = os.listdir(rt)
    except OSError:
        raise DisplayError("no runtime directory for uid %d" % user_uid)
    best = None
    for name in sorted(names):
        if not name.startswith("wayland-") or name.endswith(".lock"):
            continue
        path = os.path.join(rt, name)
        try:
            st = os.lstat(path)
        except OSError:
            continue
        if not stat.S_ISSOCK(st.st_mode) or st.st_uid != user_uid:
            continue
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.settimeout(2)
            s.connect(path)
            pid, puid, _ = system.peer_credentials(s)
        except OSError:
            s.close()
            continue
        exe = system.proc_exe(pid)
        base = os.path.basename(exe)
        if (puid != user_uid or not system.is_trusted_binary(exe)
                or base.lower().startswith("xwayland")):
            s.close()
            continue
        start = system.proc_start_time(pid)
        # The session's real compositor is the oldest one; a nested compositor
        # started later by some other program loses.
        if best is None or start < best[0]:
            if best is not None:
                best[1].close()
            best = (start, s, exe)
        else:
            s.close()
    if best is None:
        raise DisplayError("no trustworthy Wayland compositor found")
    best[1].settimeout(None)
    return best[1], best[2]


def _x_servers():
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        exe = system.proc_exe(pid)
        if os.path.basename(exe) in ("Xorg", "X", "Xorg.bin", "Xwayland") and \
                system.is_trusted_binary(exe):
            yield pid, system.proc_cmdline(pid)


def _read_as(uid, gid, path):
    r = subprocess.run(["/bin/cat", "--", path], capture_output=True, timeout=5,
                       user=uid, group=gid, extra_groups=[])
    if r.returncode != 0 or not r.stdout or len(r.stdout) > 65536:
        return None
    return r.stdout


def _x11_cookie(sess):
    display = sess.display
    if not display:
        display = system.proc_environ(sess.leader).get("DISPLAY", "")
    if not display:
        raise DisplayError("session has no X11 display")
    for pid, argv in _x_servers():
        in_session = False
        if display not in argv:
            other = system.session_for_pid(pid)
            in_session = other is not None and other.path == sess.path
            if not in_session:
                continue
        if "-auth" not in argv:
            continue
        idx = argv.index("-auth")
        if idx + 1 >= len(argv):
            continue
        st = system.proc_status(pid)
        try:
            xuid = int(st["Uid"].split()[0])
            xgid = int(st["Gid"].split()[0])
        except (KeyError, ValueError, IndexError):
            continue
        if xuid not in (0, sess.uid):
            continue
        data = _read_as(xuid, xgid, argv[idx + 1])
        if data:
            return display, data
    # Fallback: the Xauthority the display manager put into the session environment.
    xauth = system.proc_environ(sess.leader).get("XAUTHORITY")
    if xauth:
        data = _read_as(sess.uid, pwd.getpwuid(sess.uid).pw_gid, xauth)
        if data:
            return display, data
    raise DisplayError("could not find X11 authorization for %s" % display)


def prepare(sess):
    uid, gid = dialog_account()
    prep = PreparedDisplay()
    try:
        rt = _private_dir(uid, gid)
        prep._remove.append(rt)
        prep.env = {
            "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
            "HOME": DIALOG_HOME,
            "USER": DIALOG_USER,
            "LOGNAME": DIALOG_USER,
            "XDG_RUNTIME_DIR": rt,
            "XDG_CACHE_HOME": os.path.join(DIALOG_HOME, ".cache"),
            "XDG_CONFIG_HOME": os.path.join(DIALOG_HOME, ".config"),
            "GSETTINGS_BACKEND": "memory",
            "NO_AT_BRIDGE": "1",
            "GTK_A11Y": "none",
            "LANG": _session_lang(sess),
        }
        if sess.type == "wayland":
            s, exe = _find_wayland_socket(sess.uid)
            prep._close.append(s)
            fd = s.fileno()
            os.set_inheritable(fd, True)
            prep.pass_fds.append(fd)
            prep.env["WAYLAND_SOCKET"] = str(fd)
            prep.env["GDK_BACKEND"] = "wayland"
            prep.env["WINNUX_UAC_COMPOSITOR"] = os.path.basename(exe)
        elif sess.type == "x11":
            display, cookie = _x11_cookie(sess)
            xa = os.path.join(rt, "Xauthority")
            fd = os.open(xa, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(cookie)
            os.chown(xa, uid, gid)
            prep.env["DISPLAY"] = display
            prep.env["XAUTHORITY"] = xa
            prep.env["GDK_BACKEND"] = "x11"
        else:
            raise DisplayError("unsupported session type %r" % sess.type)
    except BaseException:
        prep.cleanup()
        raise
    return prep


def _session_lang(sess):
    env = system.proc_environ(sess.leader)
    lang = env.get("LANG", "")
    if not lang:
        try:
            with open("/etc/default/locale") as f:
                for line in f:
                    if line.startswith("LANG="):
                        lang = line.split("=", 1)[1].strip().strip('"')
        except OSError:
            pass
    return lang or "C.UTF-8"
