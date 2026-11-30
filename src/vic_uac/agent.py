"""vic-uac-agent: the polkit authentication agent for a desktop session.

It holds no authority. It receives polkit's authentication requests and forwards them
to vic-uacd, which prompts and answers polkit directly. If the daemon is not
reachable it falls back to a classic password prompt verified by polkit's own helper,
so a broken install never locks you out of administration.
"""

import ctypes
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading

import gi

gi.require_version("Polkit", "1.0")
gi.require_version("PolkitAgent", "1.0")
from gi.repository import Gio, GLib, Polkit, PolkitAgent  # noqa: E402

from . import LIBEXEC_DIR, SOCKET_PATH  # noqa: E402

AGENT_PATH = "/org/victorios/uac/AuthenticationAgent"
PROMPT_SCRIPT = os.path.join(LIBEXEC_DIR, "vic-uac-prompt")
OTHER_AGENTS = ("polkit-kde-authentication-agent-1", "polkit-gnome-authentication-agent-1",
                "polkit-mate-authentication-agent-1", "lxqt-policykit-agent", "lxpolkit",
                "polkit-agent-helper")
GNOME_EXTENSIONS = ("vic-uac@victorios", "vic-uac-legacy@victorios")
# from when this package was called winnux-uac; no longer installed
OLD_GNOME_EXTENSIONS = ("winnux-uac@winnux", "winnux-uac-legacy@winnux")

INTROSPECTION = """
<node>
  <interface name="org.freedesktop.PolicyKit1.AuthenticationAgent">
    <method name="BeginAuthentication">
      <arg type="s" name="action_id" direction="in"/>
      <arg type="s" name="message" direction="in"/>
      <arg type="s" name="icon_name" direction="in"/>
      <arg type="a{ss}" name="details" direction="in"/>
      <arg type="s" name="cookie" direction="in"/>
      <arg type="a(sa{sv})" name="identities" direction="in"/>
    </method>
    <method name="CancelAuthentication">
      <arg type="s" name="cookie" direction="in"/>
    </method>
  </interface>
</node>
"""


def log(*a):
    print("vic-uac-agent:", *a, file=sys.stderr, flush=True)


def harden():
    """No core dumps, no ptrace/proc access from other processes of this user."""
    try:
        libc = ctypes.CDLL(None)
        libc.prctl(4, 0, 0, 0, 0)  # PR_SET_DUMPABLE = 4
    except Exception:  # noqa: BLE001
        pass


class Agent:
    def __init__(self, loop):
        self.loop = loop
        self.bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        self.registered = False
        self.killed_others = False
        self.pending = {}  # cookie -> socket or Popen (fallback)
        self.lock = threading.Lock()
        node = Gio.DBusNodeInfo.new_for_xml(INTROSPECTION)
        self.bus.register_object(AGENT_PATH, node.interfaces[0], self._on_call, None, None)
        self.subject = self._session_subject()
        Gio.bus_watch_name_on_connection(self.bus, "org.freedesktop.PolicyKit1",
                                         Gio.BusNameWatcherFlags.NONE,
                                         self._polkit_appeared, self._polkit_vanished)

    # ------------------------------------------------------------- registration

    def _session_subject(self):
        sid = os.environ.get("XDG_SESSION_ID", "")
        if not sid:
            try:
                subj = Polkit.UnixSession.new_for_process_sync(os.getpid(), None)
                if subj is not None:
                    sid = subj.get_session_id()
            except GLib.Error:
                sid = ""
        if not sid:
            sid = self._display_session_id()
        if not sid:
            raise SystemExit("vic-uac-agent: cannot determine the login session")
        return ("unix-session", {"session-id": GLib.Variant("s", sid)})

    def _display_session_id(self):
        try:
            upath = self.bus.call_sync(
                "org.freedesktop.login1", "/org/freedesktop/login1",
                "org.freedesktop.login1.Manager", "GetUser", GLib.Variant("(u)", (os.getuid(),)),
                GLib.VariantType.new("(o)"), Gio.DBusCallFlags.NONE, 5000, None).unpack()[0]
            disp = self.bus.call_sync(
                "org.freedesktop.login1", upath, "org.freedesktop.DBus.Properties", "Get",
                GLib.Variant("(ss)", ("org.freedesktop.login1.User", "Display")),
                GLib.VariantType.new("(v)"), Gio.DBusCallFlags.NONE, 5000, None).unpack()[0]
            return disp[0]
        except GLib.Error:
            return ""

    def _polkit_appeared(self, *_):
        self.registered = False
        self._try_register()

    def _polkit_vanished(self, *_):
        self.registered = False

    def _try_register(self):
        if self.registered:
            return False
        locale = os.environ.get("LC_ALL") or os.environ.get("LANG") or "en_US.UTF-8"
        try:
            self.bus.call_sync(
                "org.freedesktop.PolicyKit1", "/org/freedesktop/PolicyKit1/Authority",
                "org.freedesktop.PolicyKit1.Authority", "RegisterAuthenticationAgent",
                GLib.Variant("((sa{sv})ss)", (self.subject, locale, AGENT_PATH)),
                None, Gio.DBusCallFlags.NONE, 10000, None)
            self.registered = True
            log("registered as the polkit agent for session",
                self.subject[1]["session-id"].unpack())
            return False
        except GLib.Error as e:
            if "already exists" in str(e).lower():
                self._displace_other_agent()
            else:
                log("registration failed:", e.message)
        GLib.timeout_add_seconds(3, self._try_register)
        return False

    def _displace_other_agent(self):
        """Another agent owns the session. The package disables the usual ones for new
        logins; on the first login after installing, stop the ones already running."""
        if self.killed_others:
            return
        self.killed_others = True
        desktop = os.environ.get("XDG_CURRENT_DESKTOP", "").upper()
        if "GNOME" in desktop or "UNITY" in desktop or "BUDGIE" in desktop:
            if shutil.which("gnome-extensions"):
                for uuid in GNOME_EXTENSIONS:
                    subprocess.run(["gnome-extensions", "enable", uuid],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                for uuid in OLD_GNOME_EXTENSIONS:
                    subprocess.run(["gnome-extensions", "disable", uuid],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        uid = os.getuid()
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            try:
                st = os.stat("/proc/" + entry)
                if st.st_uid != uid:
                    continue
                with open("/proc/%s/comm" % entry) as f:
                    comm = f.read().strip()
            except OSError:
                continue
            if any(comm == name[:15] for name in OTHER_AGENTS):
                log("stopping previous polkit agent", comm, entry)
                try:
                    os.kill(int(entry), signal.SIGTERM)
                except OSError:
                    pass

    # ------------------------------------------------------------- D-Bus methods

    def _on_call(self, _conn, _sender, _path, _iface, method, params, invocation):
        if method == "BeginAuthentication":
            action_id, message, icon, details, cookie, identities = params.unpack()
            t = threading.Thread(target=self._authenticate, daemon=True,
                                 args=(invocation, action_id, message, details, cookie,
                                       identities))
            t.start()
        elif method == "CancelAuthentication":
            (cookie,) = params.unpack()
            self._cancel(cookie)
            invocation.return_value(None)
        else:
            invocation.return_dbus_error("org.freedesktop.DBus.Error.UnknownMethod", method)

    def _cancel(self, cookie):
        with self.lock:
            handle = self.pending.pop(cookie, None)
        if handle is None:
            return
        try:
            if isinstance(handle, socket.socket):
                handle.shutdown(socket.SHUT_RDWR)
                handle.close()
            else:
                handle.terminate()
        except OSError:
            pass

    def _authenticate(self, invocation, action_id, message, details, cookie, identities):
        idents = []
        for kind, props in identities:
            idents.append([kind, {k: (v.unpack() if hasattr(v, "unpack") else v)
                                  for k, v in props.items()}])
        req = {"op": "polkit-auth", "action_id": action_id, "message": message,
               "details": dict(details), "cookie": cookie, "identities": idents}
        reply = self._ask_daemon(cookie, req)
        result = reply.get("result")
        if result == "fallback":
            log("daemon asked for fallback:", reply.get("reason"))
            ok = self._fallback(cookie, action_id, message, details, idents)
            result = "ok" if ok else "denied"
        with self.lock:
            self.pending.pop(cookie, None)

        def finish():
            if result == "ok":
                invocation.return_value(None)
            else:
                invocation.return_dbus_error("org.freedesktop.PolicyKit1.Error.Cancelled",
                                             "Authentication was declined (%s)"
                                             % reply.get("reason", result))
            return False
        GLib.idle_add(finish)

    def _ask_daemon(self, cookie, req):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.connect(SOCKET_PATH)
        except OSError:
            s.close()
            return {"result": "fallback", "reason": "daemon not running"}
        with self.lock:
            self.pending[cookie] = s
        try:
            s.sendall((json.dumps(req) + "\n").encode())
            buf = b""
            while b"\n" not in buf:
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
            if not buf:
                with self.lock:
                    cancelled = cookie not in self.pending
                return {"result": "cancelled" if cancelled else "fallback",
                        "reason": "cancelled" if cancelled else "daemon closed connection"}
            return json.loads(buf.split(b"\n", 1)[0])
        except (OSError, ValueError):
            return {"result": "denied", "reason": "connection lost"}
        finally:
            try:
                s.close()
            except OSError:
                pass

    # ------------------------------------------------------------- fallback

    def _fallback(self, cookie, action_id, message, details, idents):
        """Classic password prompt in the user's own session, verified by polkit's
        setuid helper (exactly what every other polkit agent does)."""
        import pwd
        uids = [int(p["uid"]) for k, p in idents if k == "unix-user" and "uid" in p]
        if not uids:
            return False
        me = os.getuid()
        if me in uids:
            uids = [me]
        choices = []
        for u in uids:
            try:
                pw = pwd.getpwuid(u)
            except KeyError:
                continue
            real = (pw.pw_gecos or "").split(",")[0] or pw.pw_name
            choices.append({"uid": u, "name": pw.pw_name, "real_name": real})
        if not choices:
            return False
        prompt = {"mode": "password", "program": details.get("program")
                  and os.path.basename(details["program"]) or "System change",
                  "action": message, "location": details.get("program", ""),
                  "publisher": "(not checked - User Account Control service unavailable)",
                  "verified": False, "details": [("Action ID", action_id)],
                  "identities": choices, "timeout": 120, "dim": False,
                  "question": "To continue, enter your password." if me in uids
                  else "To continue, enter an administrator's password."}
        try:
            proc = subprocess.Popen([sys.executable, "-I", PROMPT_SCRIPT],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        except OSError:
            return False
        with self.lock:
            self.pending[cookie] = proc
        try:
            proc.stdin.write((json.dumps(prompt) + "\n").encode())
            proc.stdin.flush()
            for _attempt in range(3):
                line = proc.stdout.readline()
                if not line:
                    return False
                msg = json.loads(line)
                if msg.get("result") != "password":
                    return False
                uid = int(msg.get("uid", -1))
                if uid not in uids:
                    return False
                if self._polkit_helper_auth(uid, cookie, msg.get("password", "")):
                    proc.stdin.write(b'{"status": "done"}\n')
                    proc.stdin.flush()
                    return True
                proc.stdin.write(b'{"status": "retry"}\n')
                proc.stdin.flush()
            return False
        except (OSError, ValueError):
            return False
        finally:
            if proc.poll() is None:
                proc.terminate()

    def _polkit_helper_auth(self, uid, cookie, password):
        done = threading.Event()
        state = {"ok": False}

        def start():
            sess = PolkitAgent.Session.new(Polkit.UnixUser.new(uid), cookie)
            state["session"] = sess  # keep a reference alive

            def on_request(s, _request, _echo_on):
                s.response(password)

            def on_completed(_s, gained):
                state["ok"] = bool(gained)
                done.set()

            sess.connect("request", on_request)
            sess.connect("completed", on_completed)
            sess.initiate()
            return False

        GLib.idle_add(start)
        done.wait(60)
        return state["ok"]


def main():
    harden()
    loop = GLib.MainLoop()
    Agent(loop)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, loop.quit)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, loop.quit)
    loop.run()
    return 0
