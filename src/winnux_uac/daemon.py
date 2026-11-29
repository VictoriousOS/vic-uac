"""winnux-uacd: the root service that decides, prompts, verifies and grants.

Clients (over /run/winnux-uac/uacd.sock, identified by SO_PEERCRED, never by what
they claim):
  * the per-session polkit agent  -> op "polkit-auth"
  * the sudo PAM hook (as root)    -> op "sudo-consent"

The prompt runs as the 'winnux-uac' system user, so no process of the requesting user
can read it, ptrace it or write an answer into it. Only the daemon (root) can tell
polkit that authentication succeeded.
"""

import glob
import json
import os
import pwd
import select
import shlex
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time

from gi.repository import Gio, GLib

from . import DIALOG_HOME, LIBEXEC_DIR, RUN_DIR, SOCKET_PATH, VERSION
from . import config, display, pam, system

PROMPT_SCRIPT = os.path.join(LIBEXEC_DIR, "winnux-uac-prompt")
PYTHON = "/usr/bin/python3"
MAX_REQUEST = 256 * 1024
MAX_CONNECTIONS_PER_UID = 6
MAX_PASSWORD_ATTEMPTS = 3

_session_locks = {}
_session_locks_guard = threading.Lock()
_conn_counts = {}
_conn_guard = threading.Lock()


def log(msg, **fields):
    extra = " ".join("%s=%s" % (k, json.dumps(v)) for k, v in fields.items())
    print(("%s %s" % (msg, extra)).strip(), file=sys.stderr, flush=True)


def _session_lock(path):
    with _session_locks_guard:
        lock = _session_locks.get(path)
        if lock is None:
            lock = _session_locks[path] = threading.Lock()
        return lock


def _client_gone(conn):
    try:
        r, _, _ = select.select([conn], [], [], 0)
        if r:
            return conn.recv(1, socket.MSG_PEEK) == b""
    except OSError:
        return True
    return False


# --------------------------------------------------------------------------- polkit

def polkit_respond(agent_uid, cookie, identity_uid):
    bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
    ident = ("unix-user", {"uid": GLib.Variant("u", identity_uid)})
    args = (bus, "org.freedesktop.PolicyKit1", "/org/freedesktop/PolicyKit1/Authority",
            "org.freedesktop.PolicyKit1.Authority")
    try:
        bus.call_sync(*args[1:], "AuthenticationAgentResponse2",
                      GLib.Variant("(us(sa{sv}))", (agent_uid, cookie, ident)),
                      None, Gio.DBusCallFlags.NONE, 10000, None)
    except GLib.Error as e:
        if "UnknownMethod" not in str(e) and "No such method" not in str(e):
            raise
        bus.call_sync(*args[1:], "AuthenticationAgentResponse",
                      GLib.Variant("(s(sa{sv}))", (cookie, ident)),
                      None, Gio.DBusCallFlags.NONE, 10000, None)


# --------------------------------------------------------------------------- prompt

def run_prompt(conn, sess, prompt_req, verify=None):
    """Show the prompt on the session's display. Returns one of
    {"result": "yes"} / {"result": "no"} / {"result": "password-ok", "uid": n} /
    {"result": "cancelled"} / {"result": "error", "reason": ...}"""
    lock = _session_lock(sess.path)
    while not lock.acquire(timeout=1):
        if _client_gone(conn):
            return {"result": "cancelled"}
    proc = prep = None
    try:
        if _client_gone(conn):
            return {"result": "cancelled"}
        try:
            prep = display.prepare(sess)
        except (display.DisplayError, OSError, KeyError) as e:
            return {"result": "error", "reason": "display: %s" % e}
        uid, gid = display.dialog_account()
        proc = subprocess.Popen(
            [PYTHON, "-I", PROMPT_SCRIPT], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            env=prep.env, user=uid, group=gid, extra_groups=[], pass_fds=prep.pass_fds,
            cwd=DIALOG_HOME, start_new_session=True, close_fds=True)
        for s in prep._close:  # the prompt has its own copy of the compositor socket now
            s.close()
        prep._close = []

        def send(obj):
            try:
                proc.stdin.write((json.dumps(obj) + "\n").encode())
                proc.stdin.flush()
            except OSError:
                pass

        send(prompt_req)
        deadline = time.monotonic() + int(prompt_req.get("timeout", 120)) + 20
        buf = b""
        attempts = 0
        out_fd = proc.stdout.fileno()
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return {"result": "no", "reason": "timeout"}
            r, _, _ = select.select([out_fd, conn], [], [], left)
            if conn in r and _client_gone(conn):
                return {"result": "cancelled"}
            if out_fd not in r:
                continue
            data = os.read(out_fd, 65536)
            if not data:
                return {"result": "error", "reason": "prompt exited (code %s)" % proc.poll()}
            buf += data
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                res = msg.get("result")
                if res == "yes" and prompt_req.get("mode") == "consent":
                    send({"status": "done"})
                    return {"result": "yes"}
                if res == "no":
                    return {"result": "no", "reason": msg.get("reason", "declined")}
                if res == "error":
                    return {"result": "error", "reason": msg.get("reason", "prompt error")}
                if res == "password" and verify is not None:
                    try:
                        chosen = int(msg.get("uid"))
                    except (TypeError, ValueError):
                        chosen = -1
                    ok, err = verify(chosen, str(msg.get("password", "")))
                    msg = None  # drop the password reference early
                    if ok:
                        send({"status": "done"})
                        return {"result": "password-ok", "uid": chosen}
                    attempts += 1
                    if attempts >= MAX_PASSWORD_ATTEMPTS:
                        send({"status": "done"})
                        return {"result": "no", "reason": "too many failed attempts"}
                    time.sleep(2)
                    send({"status": "retry", "error": "The password is incorrect. Try again."})
    finally:
        if proc is not None:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except OSError:
                    pass
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
            for f in (proc.stdin, proc.stdout):
                try:
                    f.close()
                except OSError:
                    pass
        if prep is not None:
            prep.cleanup()
        lock.release()


def make_verifier(allowed_uids):
    def verify(uid, password):
        if uid not in allowed_uids:
            return False, "That user cannot approve this request."
        info = system.user_info(uid)
        if info is None or not password:
            return False, "Unknown user."
        ok, err = pam.authenticate(info["name"], password)
        if not ok:
            log("password rejected", user=info["name"], pam=err)
        return ok, err
    return verify


# --------------------------------------------------------------------------- requests

def _identity_choices(uids, self_uid, prefer_self):
    users = [system.user_info(u) for u in uids]
    users = [u for u in users if u is not None]
    if prefer_self:
        users = [u for u in users if u["uid"] == self_uid] or users
    users.sort(key=lambda u: (u["uid"] != self_uid, u["uid"] == 0, u["name"]))
    return [{"uid": u["uid"], "name": u["name"], "real_name": u["real_name"]} for u in users]


def handle_polkit(conn, pid, uid, req):
    cfg = config.load()
    cookie = str(req.get("cookie", ""))
    action_id = str(req.get("action_id", ""))[:256]
    message = str(req.get("message", ""))[:1024]
    details = req.get("details") or {}
    if not isinstance(details, dict):
        details = {}
    details = {str(k)[:128]: str(v)[:2048] for k, v in list(details.items())[:64]}
    if not cookie or len(cookie) > 1024:
        return {"result": "error", "reason": "bad cookie"}

    sess = system.prompt_session(pid, uid)
    if sess is None:
        return {"result": "fallback", "reason": "no active local graphical session"}

    uids = []
    for ident in req.get("identities") or []:
        try:
            kind, props = ident
            if kind == "unix-user":
                uids.append(int(props["uid"]))
        except (ValueError, TypeError, KeyError):
            continue
    self_listed = uid in uids
    admin = system.is_admin(uid, cfg.admin_groups)

    # ---- describe what is being asked
    program_path = details.get("program", "")
    subj_pid = 0
    for key in ("polkit.subject-pid", "polkit.caller-pid"):
        try:
            subj_pid = int(details.get(key, "0"))
        except ValueError:
            subj_pid = 0
        if subj_pid:
            break
    subj_exe = system.proc_exe(subj_pid) if subj_pid else ""
    shown_path = program_path or subj_exe
    pub = system.publisher_for(shown_path)
    if program_path:
        name = os.path.basename(program_path)
    else:
        name = system.friendly_app_name(subj_exe) or os.path.basename(subj_exe) or "System settings"
    extra = [("Action ID", action_id)]
    if details.get("command_line"):
        extra.append(("Command", details["command_line"]))
    if subj_pid:
        chain = system.proc_name(subj_pid)
        parents = system.requester_chain(subj_pid, 3)
        extra.append(("Requested by", "%s (pid %d)%s" % (
            chain or "?", subj_pid, (" ← " + parents) if parents else "")))
    if details.get("user"):
        extra.append(("Run as", details["user"]))
    if pub["package"]:
        extra.append(("Package", pub["package"]))
    try:
        cmd_argv = shlex.split(details.get("command_line", ""))
    except ValueError:
        cmd_argv = details.get("command_line", "").split()
    if not cmd_argv and program_path:
        cmd_argv = [program_path]
    if system.runs_other_code(cmd_argv):
        pub = dict(pub, verified=False)
        extra.append(("Note", "%s runs code that your package manager has not checked"
                      % os.path.basename(cmd_argv[0])))

    # ---- decide how strong the prompt must be
    mode, why = "consent", "level=%s" % cfg.level
    if cfg.action_forces_password(action_id):
        mode, why = "password", "action always needs a password"
    elif cfg.level == "password":
        mode = "password"
    elif not (self_listed and admin):
        mode, why = "password", "user is not an administrator"
    elif cfg.level == "consent-secure" and sess.type != "wayland":
        mode, why = "password", "consent-secure on %s session" % sess.type
    elif cfg.level in ("consent-verified", "consent-secure") and not pub["verified"]:
        mode, why = "password", "program is not a verified package binary"

    choices = _identity_choices(uids, uid, prefer_self=self_listed)
    if mode == "password" and not choices:
        return {"result": "fallback", "reason": "no usable identities"}

    prompt = {
        "mode": mode,
        "program": name,
        "action": message,
        "location": shown_path,
        "publisher": pub["publisher"],
        "verified": pub["verified"],
        "details": extra,
        "identities": choices if mode == "password" else [],
        "question": ("To continue, enter your password." if mode == "password" and self_listed
                     else "To continue, enter an administrator's password."),
        "timeout": cfg.timeout,
        "dim": cfg.dim_screen,
    }
    log("polkit request", uid=uid, action=action_id, mode=mode, why=why, program=shown_path)
    verify = make_verifier({c["uid"] for c in choices}) if mode == "password" else None
    res = run_prompt(conn, sess, prompt, verify)

    if res["result"] == "error":
        log("prompt failed, falling back", uid=uid, reason=res.get("reason"))
        return {"result": "fallback", "reason": res.get("reason")}
    if res["result"] in ("yes", "password-ok"):
        identity = uid if res["result"] == "yes" else res["uid"]
        try:
            polkit_respond(uid, cookie, identity)
        except GLib.Error as e:
            log("polkit refused response", uid=uid, action=action_id, error=str(e))
            return {"result": "denied", "reason": "polkit refused"}
        log("APPROVED", uid=uid, action=action_id, via=res["result"], identity=identity)
        return {"result": "ok"}
    log("denied", uid=uid, action=action_id, reason=res.get("reason", res["result"]))
    return {"result": "denied", "reason": res.get("reason", res["result"])}


_SUDO_ARG_SHORT = set("ugpChrtUDRTg")
_SUDO_ARG_LONG = {"--user", "--group", "--prompt", "--close-from", "--host", "--role", "--type",
                  "--other-user", "--chdir", "--chroot", "--command-timeout", "--login-class"}
_SUDO_REFUSE_SHORT = set("nSAK")
_SUDO_REFUSE_LONG = {"--non-interactive", "--stdin", "--askpass", "--remove-timestamp"}


def parse_sudo(argv):
    """Return dict(command=[...], flags=set, run_as=str) or None if sudo was invoked in a
    way that must keep its classic behaviour (non-interactive, stdin, askpass)."""
    flags, run_as, i = set(), "root", 1
    while i < len(argv):
        a = argv[i]
        if a == "--":
            i += 1
            break
        if a.startswith("--"):
            key = a.split("=", 1)[0]
            if key in _SUDO_REFUSE_LONG:
                return None
            if key in _SUDO_ARG_LONG:
                val = a.split("=", 1)[1] if "=" in a else (argv[i + 1] if i + 1 < len(argv) else "")
                if key == "--user":
                    run_as = val
                i += 1 if "=" in a else 2
                continue
            flags.add(key)
            i += 1
            continue
        if a.startswith("-") and len(a) > 1:
            letters = a[1:]
            j, consumed_next = 0, False
            while j < len(letters):
                ch = letters[j]
                if ch in _SUDO_REFUSE_SHORT:
                    return None
                if ch in _SUDO_ARG_SHORT and not (ch == "h" and j == len(letters) - 1
                                                   and i + 1 >= len(argv)):
                    rest = letters[j + 1:]
                    val = rest if rest else (argv[i + 1] if i + 1 < len(argv) else "")
                    if ch == "u":
                        run_as = val
                    consumed_next = not rest
                    break
                flags.add(ch)
                j += 1
            i += 2 if consumed_next else 1
            continue
        break
    return {"command": argv[i:], "flags": flags, "run_as": run_as}


def handle_sudo(conn, pid, uid, req):
    if uid != 0:
        return {"result": "refused", "reason": "only the PAM hook may ask"}
    cfg = config.load()
    if not cfg.sudo or cfg.level == "password":
        return {"result": "refused", "reason": "disabled by configuration"}
    sudo_pid = system.proc_ppid(pid)
    exe = system.proc_exe(sudo_pid)
    if os.path.basename(exe) != "sudo" or not system.is_trusted_binary(exe):
        return {"result": "refused", "reason": "caller is not sudo"}
    user_uid = system.proc_real_uid(sudo_pid)
    info = system.user_info(user_uid) if user_uid is not None else None
    if info is None or user_uid == 0 or str(req.get("user", "")) != info["name"]:
        # sudo is asking for someone else's password (targetpw/rootpw): keep classic.
        return {"result": "refused", "reason": "not authenticating as the invoking user"}
    if not system.is_admin(user_uid, cfg.admin_groups):
        return {"result": "refused", "reason": "user is not an administrator"}
    sess = system.prompt_session(sudo_pid, user_uid)
    if sess is None:
        return {"result": "refused", "reason": "no active local graphical session"}
    if cfg.level == "consent-secure" and sess.type != "wayland":
        return {"result": "refused", "reason": "consent-secure on %s" % sess.type}
    argv = system.proc_cmdline(sudo_pid)
    parsed = parse_sudo(argv)
    if parsed is None:
        return {"result": "refused", "reason": "non-interactive sudo"}

    cmd = parsed["command"]
    flags = parsed["flags"]
    binary = ""
    if "e" in flags or os.path.basename(argv[0]) == "sudoedit" or "--edit" in flags:
        title, action = "sudoedit", "Edit files as administrator: %s" % " ".join(cmd)
        binary = exe
    elif not cmd and (flags & {"s", "i", "--shell", "--login"}):
        title, action = "Administrator shell", "Open a terminal shell with full administrator rights"
        binary = pwd.getpwnam(parsed["run_as"]).pw_shell if parsed["run_as"] else "/bin/sh"
    elif not cmd:
        title, action = "sudo", "Refresh administrator access for this terminal"
        binary = exe
    else:
        binary = cmd[0] if os.path.isabs(cmd[0]) else (shutil.which(
            cmd[0], path="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin") or "")
        title = os.path.basename(cmd[0])
        action = "Run a command as administrator from a terminal"
    pub = system.publisher_for(binary) if binary else {"verified": False, "publisher": "Unknown",
                                                         "package": ""}
    if cmd and system.runs_other_code(cmd):
        pub = dict(pub, verified=False)
    details = [("Command", " ".join(shlex.quote(a) for a in argv))]
    chain = system.requester_chain(sudo_pid, 4)
    if chain:
        details.append(("Run from", chain))
    if parsed["run_as"] not in ("root", "#0", ""):
        details.append(("Run as", parsed["run_as"]))
    if pub["package"]:
        details.append(("Package", pub["package"]))
    if cfg.level in ("consent-verified", "consent-secure") and not pub["verified"]:
        return {"result": "refused", "reason": "unverified program; password required"}
    prompt = {
        "mode": "consent", "program": title, "action": action, "location": binary,
        "publisher": pub["publisher"], "verified": pub["verified"], "details": details,
        "identities": [], "timeout": cfg.timeout, "dim": cfg.dim_screen,
    }
    log("sudo request", uid=user_uid, command=argv)
    try:
        conn.sendall(b'{"status": "prompting"}\n')
    except OSError:
        return {"result": "cancelled"}
    res = run_prompt(conn, sess, prompt)
    if res["result"] == "yes":
        log("APPROVED sudo", uid=user_uid, command=argv)
        return {"result": "approved"}
    if res["result"] == "error":
        log("sudo prompt failed, using password", uid=user_uid, reason=res.get("reason"))
        return {"result": "refused", "reason": res.get("reason")}
    log("denied sudo", uid=user_uid, command=argv, reason=res.get("reason", res["result"]))
    return {"result": "denied", "reason": res.get("reason", res["result"])}


# --------------------------------------------------------------------------- server

class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        conn = self.request
        try:
            pid, uid, _gid = system.peer_credentials(conn)
        except OSError:
            return
        with _conn_guard:
            if _conn_counts.get(uid, 0) >= MAX_CONNECTIONS_PER_UID and uid != 0:
                self._reply({"result": "error", "reason": "too many requests"})
                return
            _conn_counts[uid] = _conn_counts.get(uid, 0) + 1
        try:
            req = self._read_request()
            if req is None:
                return
            op = req.get("op")
            if op == "ping":
                reply = {"result": "pong", "version": VERSION}
            elif op == "polkit-auth":
                reply = handle_polkit(conn, pid, uid, req)
            elif op == "sudo-consent":
                reply = handle_sudo(conn, pid, uid, req)
            elif op == "status":
                cfg = config.load()
                reply = {"result": "ok", "version": VERSION, "level": cfg.level, "sudo": cfg.sudo}
            else:
                reply = {"result": "error", "reason": "unknown op"}
            self._reply(reply)
        except Exception as e:  # noqa: BLE001 - never take the daemon down
            log("internal error", error=repr(e))
            self._reply({"result": "fallback", "reason": "internal error"})
        finally:
            with _conn_guard:
                _conn_counts[uid] -= 1

    def _read_request(self):
        buf = b""
        self.request.settimeout(10)
        while b"\n" not in buf:
            chunk = self.request.recv(65536)
            if not chunk:
                return None
            buf += chunk
            if len(buf) > MAX_REQUEST:
                return None
        self.request.settimeout(None)
        try:
            req = json.loads(buf.split(b"\n", 1)[0])
        except ValueError:
            return None
        return req if isinstance(req, dict) else None

    def _reply(self, obj):
        try:
            self.request.sendall((json.dumps(obj) + "\n").encode())
        except OSError:
            pass


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def main():
    if os.geteuid() != 0:
        print("winnux-uacd must run as root", file=sys.stderr)
        return 1
    os.makedirs(RUN_DIR, mode=0o755, exist_ok=True)
    for stale in glob.glob(os.path.join(RUN_DIR, "prompt-*")):
        shutil.rmtree(stale, ignore_errors=True)
    try:
        os.unlink(SOCKET_PATH)
    except FileNotFoundError:
        pass
    old = os.umask(0o111)
    try:
        server = Server(SOCKET_PATH, Handler)
    finally:
        os.umask(old)
    os.chmod(SOCKET_PATH, 0o666)
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown).start())
    log("winnux-uacd %s listening" % VERSION, socket=SOCKET_PATH, level=config.load().level)
    try:
        server.serve_forever()
    finally:
        try:
            os.unlink(SOCKET_PATH)
        except OSError:
            pass
    return 0
