#!/bin/sh
# Upgrade from winnux-uac (this package's old name) to vic-uac: the old package must be
# removed cleanly and its settings carried over. Needs root and apt (CI container).
#   sh tests/upgrade-test.sh dist/vic-uac_<v>_all.deb [winnux-uac_<v>_all.deb]
# Without the second argument the old package is built from git commit $OLD_REV
# (the last commit before the rename; needs git and the repository history).
set -eu
export DEBIAN_FRONTEND=noninteractive
NEW=$1
OLD=${2:-}
OLD_REV=${OLD_REV:-4e910ac}
case "$NEW" in /*) ;; *) NEW=$(pwd)/$NEW ;; esac
fail() { echo "FAIL: $*" >&2; exit 1; }
step() { printf '\n== %s\n' "$*"; }

if [ -z "$OLD" ]; then
    step "build winnux-uac from $OLD_REV"
    command -v git >/dev/null || { apt-get update -qq >/dev/null; apt-get install -y -qq git >/dev/null; }
    src=$(mktemp -d)
    git -c safe.directory='*' -C "$(dirname "$0")/.." archive "$OLD_REV" | tar -x -C "$src"
    (cd "$src" && sh build-deb.sh >/dev/null)
    OLD=$(ls "$src"/dist/winnux-uac_*_all.deb)
fi
case "$OLD" in /*) ;; *) OLD=$(pwd)/$OLD ;; esac

step "install winnux-uac and change its settings"
apt-get update -qq >/dev/null
apt-get install -y -qq "$OLD" >/tmp/apt-old.log 2>&1 || { tail -40 /tmp/apt-old.log; fail "install old"; }
/usr/libexec/winnux-uac/set-config --level password --sudo no
sed -i 's/^timeout = .*/timeout = 45/' /etc/winnux-uac/uac.conf
grep -q 'winnux-uac/pam-hook' /etc/pam.d/common-auth || fail "old hook not installed"
dpkg-divert --list | grep -q winnux-uac || fail "old diversions missing"
getent passwd winnux-uac >/dev/null || fail "old user missing"
echo ok

step "install vic-uac over it"
apt-get install -y -qq "$NEW" >/tmp/apt-new.log 2>&1 || { tail -40 /tmp/apt-new.log; fail "install new"; }
grep 'winnux-uac settings' /tmp/apt-new.log || true

step "winnux-uac is gone"
status=$(dpkg-query -W -f='${db:Status-Status}' winnux-uac 2>/dev/null || true)
case "$status" in ""|not-installed|config-files) ;; *) fail "winnux-uac still $status" ;; esac
echo "winnux-uac: ${status:-not-installed}"
if dpkg-divert --list | grep winnux; then fail "winnux diversions left"; fi
dpkg-divert --list | grep -q 'polkit-kde-authentication-agent-1.*vic-uac' || fail "KDE agent not diverted by vic-uac"
getent passwd winnux-uac >/dev/null && fail "winnux-uac user left"
getent group winnux-uac >/dev/null && fail "winnux-uac group left"
for p in /etc/winnux-uac /var/lib/winnux-uac /etc/pam.d/winnux-uac /etc/xdg/autostart/winnux-uac-agent.desktop \
         /etc/systemd/system/multi-user.target.wants/winnux-uacd.service /usr/lib/winnux-uac /usr/libexec/winnux-uac; do
    [ ! -e "$p" ] && [ ! -L "$p" ] || fail "$p left behind"
done
echo ok

step "PAM stack has only the vic-uac hook"
grep -v '^#' /etc/pam.d/common-auth | grep -v '^$'
grep -q winnux /etc/pam.d/common-auth && fail "winnux hook left in PAM"
[ "$(grep -c 'pam-hook' /etc/pam.d/common-auth)" = 1 ] || fail "expected exactly one hook"
grep -q '/usr/libexec/vic-uac/pam-hook' /etc/pam.d/common-auth || fail "vic-uac hook missing"
echo ok

step "settings carried over"
grep -E '^(level|sudo|timeout|always_password) ' /etc/vic-uac/uac.conf
grep -q '^level = password' /etc/vic-uac/uac.conf || fail "level not carried over"
grep -q '^sudo = no' /etc/vic-uac/uac.conf || fail "sudo not carried over"
grep -q '^timeout = 45' /etc/vic-uac/uac.conf || fail "timeout not carried over"
grep -q '^always_password = org.victorios.uac.\* org.winnux.setup.vic-uac$' /etc/vic-uac/uac.conf \
    || fail "always_password ids not renamed"
vic-uac status --json | grep -q '"level": "password"' || { vic-uac status --json; fail "status level"; }
echo ok

step "service and user"
[ -L /etc/systemd/system/multi-user.target.wants/vic-uacd.service ] || fail "vic-uacd not enabled"
[ "$(stat -c %U:%a /var/lib/vic-uac)" = "vic-uac:700" ] || fail "vic-uac home"
echo ok

step "purge both"
apt-get purge -y -qq vic-uac >/dev/null 2>&1
dpkg --purge winnux-uac >/dev/null 2>&1 || true
grep -q pam-hook /etc/pam.d/common-auth && fail "hook left in PAM"
dpkg-divert --list | grep -qE 'vic-uac|winnux' && fail "diversions left behind"
getent passwd vic-uac >/dev/null && fail "vic-uac user left behind"

printf '\nUPGRADE TESTS PASSED\n'
