"""Helpers the root daemon uses to learn trustworthy facts about the system:
logind sessions, processes, group membership and package ownership of binaries."""

import glob
import grp
import hashlib
import os
import pwd
import struct
import socket
import subprocess

from gi.repository import Gio, GLib

LOGIN1 = "org.freedesktop.login1"


# --------------------------------------------------------------------------- logind

def _system_bus():
    return Gio.bus_get_sync(Gio.BusType.SYSTEM, None)


def _call(bus, dest, path, iface, method, args, reply_type):
    return bus.call_sync(dest, path, iface, method, args,
                         GLib.VariantType.new(reply_type) if reply_type else None,
                         Gio.DBusCallFlags.NONE, 5000, None)


def _props(bus, path, iface):
    v = _call(bus, LOGIN1, path, "org.freedesktop.DBus.Properties", "GetAll",
              GLib.Variant("(s)", (iface,)), "(a{sv})")
    return v.unpack()[0]


class Session:
    def __init__(self, path, props):
        self.path = path
        self.id = props.get("Id", "")
        self.uid = props.get("User", (None,))[0]
        self.name = props.get("Name", "")
        self.type = props.get("Type", "")          # x11, wayland, tty, mir, unspecified
        self.display = props.get("Display", "")     # X11 display, e.g. ":0"
        self.remote = bool(props.get("Remote", True))
        self.active = bool(props.get("Active", False))
        self.klass = props.get("Class", "")
        self.leader = int(props.get("Leader", 0))
        self.seat = (props.get("Seat") or ("", ""))[0]

    @property
    def graphical(self):
        return self.type in ("x11", "wayland")

    def usable_for_prompt(self, uid):
        return (self.uid == uid and self.active and not self.remote and self.graphical
                and self.klass == "user")

    def __repr__(self):
        return "<Session %s uid=%s type=%s active=%s remote=%s>" % (
            self.id, self.uid, self.type, self.active, self.remote)


def session_for_pid(pid):
    """The logind session the pid belongs to, or None."""
    bus = _system_bus()
    try:
        path = _call(bus, LOGIN1, "/org/freedesktop/login1", LOGIN1 + ".Manager",
                     "GetSessionByPID", GLib.Variant("(u)", (pid,)), "(o)").unpack()[0]
    except GLib.Error:
        return None
    return Session(path, _props(bus, path, LOGIN1 + ".Session"))


def display_session_for_uid(uid):
    """The user's primary graphical session (what sd_uid_get_display() returns)."""
    bus = _system_bus()
    try:
        upath = _call(bus, LOGIN1, "/org/freedesktop/login1", LOGIN1 + ".Manager",
                      "GetUser", GLib.Variant("(u)", (uid,)), "(o)").unpack()[0]
        disp = _props(bus, upath, LOGIN1 + ".User").get("Display")
    except GLib.Error:
        return None
    if not disp or not disp[1] or disp[1] == "/":
        return None
    return Session(disp[1], _props(bus, disp[1], LOGIN1 + ".Session"))


def prompt_session(pid, uid):
    """Find the local, active graphical session where a prompt for (pid, uid) may be shown.

    Processes started by modern desktops often live in systemd user scopes rather than the
    session scope, so fall back to the user's display session exactly like polkit does.
    A process that *is* inside a session (e.g. an SSH login) must use that session.
    """
    sess = session_for_pid(pid)
    if sess is None:
        sess = display_session_for_uid(uid)
    if sess is not None and sess.usable_for_prompt(uid):
        return sess
    return None


# --------------------------------------------------------------------------- processes

def peer_credentials(sock):
    data = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", data)  # pid, uid, gid


def proc_status(pid):
    out = {}
    try:
        with open("/proc/%d/status" % pid) as f:
            for line in f:
                k, _, v = line.partition(":")
                out[k] = v.strip()
    except OSError:
        pass
    return out


def proc_ppid(pid):
    try:
        return int(proc_status(pid).get("PPid", "0"))
    except ValueError:
        return 0


def proc_real_uid(pid):
    try:
        return int(proc_status(pid)["Uid"].split()[0])
    except (KeyError, ValueError, IndexError):
        return None


def proc_exe(pid):
    try:
        return os.readlink("/proc/%d/exe" % pid)
    except OSError:
        return ""


def proc_cmdline(pid):
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            raw = f.read()
    except OSError:
        return []
    return [a.decode(errors="replace") for a in raw.split(b"\0") if a]


def proc_name(pid):
    return proc_status(pid).get("Name", "")


def proc_start_time(pid):
    try:
        with open("/proc/%d/stat" % pid) as f:
            data = f.read()
        return int(data[data.rindex(")") + 2:].split()[19])
    except (OSError, ValueError, IndexError):
        return 1 << 62


def proc_environ(pid):
    try:
        with open("/proc/%d/environ" % pid, "rb") as f:
            raw = f.read()
    except OSError:
        return {}
    env = {}
    for item in raw.split(b"\0"):
        k, sep, v = item.partition(b"=")
        if sep:
            env[k.decode(errors="replace")] = v.decode(errors="replace")
    return env


def is_trusted_binary(path):
    """Root-owned, not group/world writable, living in a system directory."""
    if not path.startswith(("/usr/", "/bin/", "/sbin/", "/lib/", "/lib64/", "/opt/")):
        return False
    try:
        st = os.stat(path)
    except OSError:
        return False
    return st.st_uid == 0 and not (st.st_mode & 0o022)


def requester_chain(pid, depth=4):
    """Human readable parent chain like 'bash <- konsole'."""
    names = []
    cur = pid
    for _ in range(depth):
        cur = proc_ppid(cur)
        if cur <= 1:
            break
        names.append(proc_name(cur) or str(cur))
    return " ← ".join(names)


# --------------------------------------------------------------------------- users

def user_info(uid):
    try:
        pw = pwd.getpwuid(uid)
    except KeyError:
        return None
    real = pw.pw_gecos.split(",")[0].strip() if pw.pw_gecos else ""
    return {"uid": uid, "name": pw.pw_name, "real_name": real or pw.pw_name,
            "gid": pw.pw_gid}


def is_admin(uid, admin_groups):
    info = user_info(uid)
    if info is None:
        return False
    if uid == 0:
        return True
    try:
        groups = set(os.getgrouplist(info["name"], info["gid"]))
    except OSError:
        return False
    for name in admin_groups:
        try:
            if grp.getgrnam(name).gr_gid in groups:
                return True
        except KeyError:
            continue
    return False


# --------------------------------------------------------------------------- packages

def _dpkg_query(*args):
    try:
        r = subprocess.run(["dpkg-query", *args], capture_output=True, text=True, timeout=5,
                           env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"})
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else None


def _path_variants(path):
    real = os.path.realpath(path)
    out = []
    for p in (path, real):
        if not p:
            continue
        out.append(p)
        # usr-merge: dpkg may know the file under /bin or /usr/bin
        if p.startswith("/usr/"):
            out.append(p[4:])
        else:
            out.append("/usr" + p)
    seen, res = set(), []
    for p in out:
        if p not in seen:
            seen.add(p)
            res.append(p)
    return res


def _md5sums_for(pkg):
    candidates = ["/var/lib/dpkg/info/%s.md5sums" % pkg]
    if ":" not in pkg:
        candidates += glob.glob("/var/lib/dpkg/info/%s:*.md5sums" % glob.escape(pkg))
    sums = {}
    for c in candidates:
        try:
            with open(c, encoding="utf-8", errors="replace") as f:
                for line in f:
                    parts = line.rstrip("\n").split("  ", 1)
                    if len(parts) == 2:
                        sums["/" + parts[1]] = parts[0]
        except OSError:
            continue
    return sums


def publisher_for(path):
    """Describe who 'published' a binary: the Debian package that owns it, verified
    against dpkg's checksum database. Returns dict(verified, publisher, package)."""
    result = {"verified": False, "publisher": "Unknown", "package": ""}
    if not path or not os.path.isabs(path):
        return result
    pkg, known_as = None, None
    for variant in _path_variants(path):
        out = _dpkg_query("-S", variant)
        if out:
            line = out.splitlines()[0]
            if ": " in line:
                pkg = line.split(": ", 1)[0].split(",")[0].strip()
                known_as = variant
                break
    if not pkg:
        return result
    result["package"] = pkg
    maint = _dpkg_query("-W", "-f=${Maintainer}", pkg) or ""
    maint = maint.split("<")[0].strip() or pkg
    expected = None
    sums = _md5sums_for(pkg)
    for variant in _path_variants(known_as):
        if variant in sums:
            expected = sums[variant]
            break
    if expected:
        try:
            h = hashlib.md5(usedforsecurity=False)
        except TypeError:
            h = hashlib.md5()
        try:
            with open(os.path.realpath(path), "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            if h.hexdigest() == expected:
                result["verified"] = True
        except OSError:
            pass
    result["publisher"] = maint if result["verified"] else "%s (file modified!)" % maint
    if not expected:
        result["publisher"] = maint
        result["verified"] = is_trusted_binary(os.path.realpath(path))
    return result


# Programs that run *other* code given on their command line. A verified /bin/sh
# says nothing about the script it is asked to run, so `pkexec sh -c ...` or
# `sudo python3 evil.py` must not count as a verified program.
_CODE_RUNNERS = {
    "sh", "bash", "dash", "zsh", "ksh", "mksh", "fish", "csh", "tcsh", "busybox",
    "python", "pypy", "perl", "ruby", "node", "nodejs", "php", "lua", "luajit", "tclsh",
    "wish", "awk", "gawk", "mawk", "nawk", "pwsh", "expect", "gdb", "java",
    "env", "nice", "ionice", "nohup", "timeout", "stdbuf", "setsid", "chrt", "taskset",
    "xargs", "script", "su", "sudo", "pkexec", "runuser", "unshare", "nsenter", "chroot",
    "systemd-run", "flock", "watch", "time", "strace", "ltrace", "valgrind",
    "winnux-setup-install", "setup-install",
}
# Package tools are trusted for packages from your signed repositories, but not for a
# local .deb file, which is code nobody has checked.
_PACKAGE_TOOLS = {"apt", "apt-get", "dpkg", "gdebi", "pkcon", "aptdcon"}


def runs_other_code(argv):
    """True when argv[0] is an interpreter/launcher that was given something to run.
    An interpreter with no arguments (an interactive root shell) is not flagged."""
    if not argv:
        return False
    if os.path.basename(argv[0]) in _PACKAGE_TOOLS:
        return any(a.endswith(".deb") or a in ("-i", "--install", "--unpack") for a in argv[1:])
    base = os.path.basename(argv[0])
    stem = base.rstrip("0123456789.")  # python3.12 -> python, perl5.36 -> perl
    return (base in _CODE_RUNNERS or stem in _CODE_RUNNERS) and len(argv) > 1


def friendly_app_name(exe_path):
    """Map an executable to the Name= of a .desktop file, if any."""
    base = os.path.basename(exe_path)
    if not base:
        return ""
    for d in ("/usr/share/applications", "/usr/local/share/applications"):
        for f in glob.glob(os.path.join(d, "*.desktop")):
            try:
                with open(f, encoding="utf-8", errors="replace") as fh:
                    text = fh.read(16384)
            except OSError:
                continue
            name = exec_bin = None
            in_entry = False
            for line in text.splitlines():
                if line.startswith("["):
                    in_entry = line.strip() == "[Desktop Entry]"
                    continue
                if not in_entry:
                    continue
                if line.startswith("Name=") and name is None:
                    name = line[5:].strip()
                elif line.startswith("Exec=") and exec_bin is None:
                    parts = line[5:].split()
                    if parts:
                        if parts[0] == "env":
                            parts = [p for p in parts[1:] if "=" not in p] or [""]
                        exec_bin = os.path.basename(parts[0])
            if name and exec_bin == base:
                return name
    return ""
