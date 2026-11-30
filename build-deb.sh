#!/bin/sh
# Build vic-uac_<version>_all.deb into ./dist using only dpkg-deb.
#   ./build-deb.sh
# From Windows / macOS with Docker:
#   docker run --rm -v "$PWD:/src" -w /src ubuntu:24.04 sh build-deb.sh
set -eu

cd "$(dirname "$0")"
# CI passes VIC_VERSION (e.g. from a v1.2.0 tag); otherwise use the source version.
VERSION=${VIC_VERSION:-$(sed -n 's/^VERSION = "\(.*\)"/\1/p' src/vic_uac/__init__.py)}
case "$VERSION" in
    [0-9]*) ;;
    *) echo "Invalid version '$VERSION' (must start with a digit)" >&2; exit 1 ;;
esac
PKG=vic-uac
STAGE=build/${PKG}_${VERSION}_all
rm -rf "$STAGE"
mkdir -p dist

d() { install -d -m 0755 "$STAGE/$1"; }
f() { install -D -m "$1" "$2" "$STAGE/$3"; }

# Python package
d usr/lib/vic-uac/vic_uac
for py in src/vic_uac/*.py; do
    f 0644 "$py" "usr/lib/vic-uac/vic_uac/$(basename "$py")"
done
sed -i "s/^VERSION = \".*\"/VERSION = \"$VERSION\"/" "$STAGE/usr/lib/vic-uac/vic_uac/__init__.py"

# Executables
for x in libexec/*; do f 0755 "$x" "usr/libexec/vic-uac/$(basename "$x")"; done
for x in bin/*; do f 0755 "$x" "usr/bin/$(basename "$x")"; done

# System integration
f 0644 data/systemd/vic-uacd.service      usr/lib/systemd/system/vic-uacd.service
f 0644 data/autostart/vic-uac-agent.desktop etc/xdg/autostart/vic-uac-agent.desktop
f 0644 data/pam/vic-uac                   etc/pam.d/vic-uac
f 0644 data/pam/pam-config                   usr/share/pam-configs/vic-uac
f 0644 data/polkit/org.victorios.uac.policy     usr/share/polkit-1/actions/org.victorios.uac.policy
f 0644 data/uac.conf                         etc/vic-uac/uac.conf
f 0644 data/cinnamon/polkitAuthenticationAgent.js usr/share/vic-uac/cinnamon/polkitAuthenticationAgent.js
f 0644 debian/common.sh                      usr/share/vic-uac/maint-common.sh
for ext in data/gnome-shell/*/; do
    uuid=$(basename "$ext")
    for file in "$ext"*; do
        f 0644 "$file" "usr/share/gnome-shell/extensions/$uuid/$(basename "$file")"
    done
done
f 0644 README.md                             usr/share/doc/vic-uac/README.md
sh debian/make-copyright.sh vic-uac LICENSE > build/copyright.tmp
f 0644 build/copyright.tmp                    usr/share/doc/vic-uac/copyright

# Control files
d DEBIAN
SIZE=$(du -sk "$STAGE" | cut -f1)
sed -e "s/@VERSION@/$VERSION/" -e "s/@SIZE@/$SIZE/" debian/control > "$STAGE/DEBIAN/control"
install -m 0644 debian/conffiles "$STAGE/DEBIAN/conffiles"
for s in postinst prerm postrm; do install -m 0755 "debian/$s" "$STAGE/DEBIAN/$s"; done

# Normalise line endings in case the tree was checked out on Windows.
find "$STAGE" -type f \( -name '*.py' -o -name '*.sh' -o -name '*.desktop' -o -name '*.conf' \
    -o -name '*.service' -o -name '*.js' -o -name '*.json' -o -name '*.policy' \) \
    -exec sed -i 's/\r$//' {} +
for x in "$STAGE"/usr/bin/* "$STAGE"/usr/libexec/vic-uac/* "$STAGE"/DEBIAN/* \
         "$STAGE"/etc/pam.d/* "$STAGE"/usr/share/pam-configs/*; do
    sed -i 's/\r$//' "$x"
done

dpkg-deb --root-owner-group -Zxz --build "$STAGE" "dist/${PKG}_${VERSION}_all.deb"
echo "Built dist/${PKG}_${VERSION}_all.deb"
