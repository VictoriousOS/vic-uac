#!/bin/sh
# Install-level smoke test for the built package. Needs root and apt (CI container).
#   sh tests/ci-test.sh dist/winnux-uac_*_all.deb
set -eu
DEB=$1
case "$DEB" in /*|./*) ;; *) DEB=./$DEB ;; esac   # apt needs a path, not "dir/name"
export DEBIAN_FRONTEND=noninteractive
PY="python3 -I -c"
LIB='import sys; sys.path.insert(0, "/usr/lib/winnux-uac");'

step() { printf '\n== %s\n' "$*"; }
fail() { echo "FAIL: $*" >&2; exit 1; }

step "install"
apt-get update -qq >/dev/null
apt-get install -y -qq "$DEB" >/tmp/apt.log 2>&1 || { tail -40 /tmp/apt.log; fail "apt install"; }
# enabled even without a running systemd (as when an image is built in a chroot)
[ -L /etc/systemd/system/multi-user.target.wants/winnux-uacd.service ] \
    || fail "winnux-uacd not enabled"

step "PAM stack"
grep -v '^#' /etc/pam.d/common-auth | grep -v '^$'
grep -q 'pam-hook' /etc/pam.d/common-auth || fail "sudo hook not in common-auth"
first=$(grep -v '^#' /etc/pam.d/common-auth | grep '^auth' | head -1)
echo "$first" | grep -q 'success=2.*pam_exec' || fail "hook must jump over pam_unix on success"
PAM_SERVICE=login PAM_TYPE=auth /usr/libexec/winnux-uac/pam-hook && fail "hook must refuse non-sudo services"

step "system user and diversions"
getent passwd winnux-uac >/dev/null || fail "no winnux-uac user"
[ "$(stat -c %U:%a /var/lib/winnux-uac)" = "winnux-uac:700" ] || fail "bad home perms"
dpkg-divert --list | grep -q 'polkit-kde-authentication-agent-1.*winnux-uac' || fail "KDE agent not diverted"

step "python modules"
python3 -m py_compile /usr/lib/winnux-uac/winnux_uac/*.py
$PY "$LIB"'
from winnux_uac import config, daemon, system, display, pam, cli, agent, dialog, settings_app
c = config.load()
assert c.level == "consent-verified", c.level
assert c.action_forces_password("org.winnux.uac.configure")
P = daemon.parse_sudo
assert P(["sudo", "apt", "install", "x"])["command"] == ["apt", "install", "x"]
assert P(["sudo", "-u", "bob", "ls"])["run_as"] == "bob"
assert P(["sudo", "-ubob", "ls"])["command"] == ["ls"]
assert P(["sudo", "-n", "ls"]) is None and P(["sudo", "-nS", "ls"]) is None
assert P(["sudo", "--stdin", "ls"]) is None and P(["sudo", "-A", "ls"]) is None
assert P(["sudo", "--user=bob", "--", "rm", "x"])["command"] == ["rm", "x"]
p = system.publisher_for("/usr/bin/apt")
assert p["verified"] and p["package"] == "apt", p
R = system.runs_other_code
assert R(["/bin/sh", "-c", "x"]) and R(["python3.12", "a.py"]) and R(["env", "X=1", "id"])
assert not R(["/bin/bash"]) and not R(["apt", "install", "x"]) and R(["apt", "install", "./x.deb"]) and R(["dpkg", "-i", "x"])
open("/tmp/evil", "w").write("#!/bin/sh\n")
assert not system.publisher_for("/tmp/evil")["verified"]
print("ok")
'

step "tamper detection"
cp /usr/bin/apt /tmp/apt.bak && printf x >> /usr/bin/apt
$PY "$LIB"'
from winnux_uac import system
p = system.publisher_for("/usr/bin/apt")
assert not p["verified"] and "modified" in p["publisher"], p
print("ok")
'
cp /tmp/apt.bak /usr/bin/apt

step "PAM password check"
id ci-alice >/dev/null 2>&1 || useradd -m -G sudo ci-alice
echo 'ci-alice:Secret-123' | chpasswd
$PY "$LIB"'
from winnux_uac import pam
assert pam.authenticate("ci-alice", "Secret-123")[0]
assert not pam.authenticate("ci-alice", "wrong")[0]
print("ok")
'

step "daemon"
mkdir -p /run/winnux-uac
/usr/libexec/winnux-uac/winnux-uacd >/tmp/uacd.log 2>&1 &
DPID=$!
i=0; while [ ! -S /run/winnux-uac/uacd.sock ] && [ $i -lt 50 ]; do sleep 0.1; i=$((i+1)); done
winnux-uac status | tee /tmp/status
grep -q 'daemon: running' /tmp/status || fail "daemon not answering"
su ci-alice -s /bin/sh -c "python3 -I -c '
import socket, json
s = socket.socket(socket.AF_UNIX); s.connect(\"/run/winnux-uac/uacd.sock\")
s.sendall(json.dumps({\"op\": \"sudo-consent\", \"user\": \"ci-alice\"}).encode() + b\"\n\")
r = json.loads(s.recv(4096)); print(r)
assert r[\"result\"] == \"refused\", r
'" || fail "non-root sudo-consent must be refused"
kill $DPID

step "remove / purge"
apt-get purge -y -qq winnux-uac >/dev/null 2>&1
grep -q winnux /etc/pam.d/common-auth && fail "hook left in PAM"
dpkg-divert --list | grep -q winnux && fail "diversions left behind"
getent passwd winnux-uac >/dev/null && fail "system user left behind"

printf '\nALL TESTS PASSED\n'
