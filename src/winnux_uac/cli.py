"""winnux-uac: command line front end, plus the root-only set-config and sudo hook."""

import argparse
import json
import os
import socket
import subprocess
import sys

from . import LIBEXEC_DIR, SOCKET_PATH, VERSION
from . import config


def _daemon(req, timeout=5, on_status=None):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(SOCKET_PATH)
        s.sendall((json.dumps(req) + "\n").encode())
        buf = b""
        while True:
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                msg = json.loads(line)
                if "result" in msg:
                    return msg
                if on_status is not None:
                    on_status(msg)
            chunk = s.recv(65536)
            if not chunk:
                return None
            buf += chunk
    except (OSError, ValueError):
        return None
    finally:
        s.close()


def main(argv=None):
    p = argparse.ArgumentParser(prog="winnux-uac", description="Winnux User Account Control")
    sub = p.add_subparsers(dest="cmd")
    st = sub.add_parser("status", help="show the current configuration and service state")
    st.add_argument("--json", action="store_true", help="machine-readable output")
    lv = sub.add_parser("level", help="change the UAC level (asks for a password)")
    lv.add_argument("level", choices=config.LEVELS)
    sd = sub.add_parser("sudo", help="use the UAC prompt for sudo in desktop terminals")
    sd.add_argument("state", choices=("on", "off"))
    sub.add_parser("levels", help="explain the levels")
    sub.add_parser("settings", help="open the settings window")
    args = p.parse_args(argv)

    if args.cmd in (None, "status"):
        cfg = config.load()
        ping = _daemon({"op": "ping"})
        if getattr(args, "json", False):
            print(json.dumps({"version": VERSION, "level": cfg.level, "sudo": cfg.sudo,
                              "daemon": bool(ping)}))
            return 0
        print("Winnux UAC %s" % VERSION)
        print("  level : %s  - %s" % (cfg.level, config.LEVEL_DESCRIPTIONS[cfg.level]))
        print("  sudo  : %s" % ("prompt in desktop terminals" if cfg.sudo else "classic password"))
        print("  daemon: %s" % ("running" if ping else "NOT RUNNING (classic passwords are used)"))
        return 0
    if args.cmd == "levels":
        for lvl in config.LEVELS:
            print("%-17s %s" % (lvl, config.LEVEL_DESCRIPTIONS[lvl]))
        return 0
    if args.cmd == "settings":
        os.execvp("winnux-uac-settings", ["winnux-uac-settings"])
    set_config = os.path.join(LIBEXEC_DIR, "set-config")
    if args.cmd == "level":
        return subprocess.call(["pkexec", set_config, "--level", args.level])
    if args.cmd == "sudo":
        return subprocess.call(["pkexec", set_config, "--sudo",
                                "yes" if args.state == "on" else "no"])
    return 1


def set_config_main(argv=None):
    """Runs as root via pkexec (action org.winnux.uac.configure)."""
    if os.geteuid() != 0:
        print("set-config must run as root", file=sys.stderr)
        return 1
    p = argparse.ArgumentParser(prog="set-config")
    p.add_argument("--level", choices=config.LEVELS)
    p.add_argument("--sudo", choices=("yes", "no"))
    args = p.parse_args(argv)
    changes = {}
    if args.level:
        changes["level"] = args.level
    if args.sudo:
        changes["sudo"] = args.sudo
    if not changes:
        return 0
    config.update(changes)
    who = os.environ.get("PKEXEC_UID", "?")
    subprocess.call(["logger", "-t", "winnux-uac",
                     "configuration changed by uid %s: %s" % (who, changes)])
    return 0


def sudo_hook_main():
    """Called (as root) through pam_exec from the sudo PAM stack.
    Exit 0 = the user approved; anything else = continue with the normal password."""
    if os.environ.get("PAM_SERVICE") not in ("sudo", "sudo-i") or \
            os.environ.get("PAM_TYPE") != "auth" or os.geteuid() != 0:
        return 1
    user = os.environ.get("PAM_USER", "")
    def on_status(msg):
        if msg.get("status") == "prompting":
            print("[Winnux UAC] Answer the User Account Control prompt on your screen…",
                  flush=True)

    reply = _daemon({"op": "sudo-consent", "user": user}, timeout=None, on_status=on_status)
    if reply is None:
        return 1
    result = reply.get("result")
    if result == "approved":
        return 0
    if result == "denied":
        # pam_exec cannot tell "declined" from "not handled", so sudo continues with
        # its normal password prompt; say so instead of leaving the user puzzled.
        print("[Winnux UAC] Declined. Press Ctrl+C to cancel, or type your password.",
              flush=True)
    return 1
