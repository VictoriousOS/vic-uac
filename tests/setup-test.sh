#!/bin/sh
# Test the Windows-style setup package (WinnuxUAC-Setup-<v>.deb): silent install into
# /Program Files, UAC working through the relocation links, Repair, Change, Uninstall.
# Needs root and apt (CI container).
#   sh tests/setup-test.sh dist/WinnuxUAC-Setup-<v>.deb
set -eu
export DEBIAN_FRONTEND=noninteractive
DEB=$1
case "$DEB" in /*|./*) ;; *) DEB=./$DEB ;; esac
fail() { echo "FAIL: $*" >&2; exit 1; }
step() { printf '\n== %s\n' "$*"; }
DIR="/Program Files/Winnux/Winnux User Account Control"
ENGINE=/usr/share/winnux-setup/engine/winnux-uac

step "silent install"
apt-get update -qq >/dev/null
WINNUX_SETUP_SILENT=1 WINNUX_SETUP_OPTIONS="level=password sudo=no" \
    apt-get install -y -qq "$DEB" >/tmp/apt.log 2>&1 || { tail -40 /tmp/apt.log; fail "install"; }
[ -f "$DIR/lib/winnux_uac/daemon.py" ] || fail "not in Program Files"
[ "$(readlink /usr/lib/winnux-uac)" = "$DIR/lib" ] || fail "lib link"
[ "$(readlink /usr/libexec/winnux-uac)" = "$DIR/libexec" ] || fail "libexec link"
grep -q '^level = password' /etc/winnux-uac/uac.conf || fail "level option not applied"
grep -q '^sudo = no' /etc/winnux-uac/uac.conf || fail "sudo option not applied"
grep -q pam-hook /etc/pam.d/common-auth || fail "PAM hook missing (package postinst did not run)"
getent passwd winnux-uac >/dev/null || fail "system user missing"
ls /usr/local/share/applications/winnux-winnux-uac-settings.desktop >/dev/null || fail "Start Menu shortcut"
grep -q '<Name>Winnux</Name>' /etc/xdg/menus/applications-merged/winnux-winnux.menu || fail "Winnux menu folder"
echo ok

step "UAC runs from Program Files"
winnux-uac status --json
mkdir -p /run/winnux-uac
/usr/libexec/winnux-uac/winnux-uacd >/tmp/uacd.log 2>&1 &
i=0; while [ ! -S /run/winnux-uac/uacd.sock ] && [ $i -lt 50 ]; do sleep 0.1; i=$((i+1)); done
winnux-uac status | grep -q 'daemon: running' || { cat /tmp/uacd.log; fail "daemon"; }
kill %1 2>/dev/null || true
PAM_SERVICE=login PAM_TYPE=auth /usr/libexec/winnux-uac/pam-hook && fail "pam hook must refuse login"
echo ok

step "Change, Repair"
"$ENGINE/backend" modify level=consent-verified | tail -1
grep -q '^level = consent-verified' /etc/winnux-uac/uac.conf || fail "modify"
grep -q '^sudo = no' /etc/winnux-uac/uac.conf || fail "modify reset another option"
rm "$DIR/libexec/set-config"
"$ENGINE/backend" repair | tail -1
[ -x "$DIR/libexec/set-config" ] || fail "repair"

step "polkit: changing/removing UAC always needs a password"
grep -q 'org.winnux.setup.winnux-uac' /usr/share/polkit-1/actions/org.winnux.setup.winnux-uac.policy
grep -q 'org.winnux.setup.winnux-uac' /etc/winnux-uac/uac.conf || fail "always_password rule"

step "Uninstall"
"$ENGINE/backend" remove | tail -1
dpkg -s winnux-uac >/dev/null 2>&1 && fail "still installed"
[ ! -e "/Program Files/Winnux" ] || fail "Program Files folder left behind"
[ ! -e /usr/lib/winnux-uac ] && [ ! -e /usr/libexec/winnux-uac ] || fail "links left behind"
grep -q winnux /etc/pam.d/common-auth && fail "PAM hook left behind"
[ ! -e /usr/local/share/applications/winnux-winnux-uac-settings.desktop ] || fail "shortcut left"

printf '\nSETUP PACKAGE TESTS PASSED\n'
