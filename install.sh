#!/bin/sh
# Winnux UAC installer.
#
#   curl -fsSL <release>/install.sh | sudo sh                 install the latest release
#   curl -fsSL <release>/install.sh | sudo sh -s -- --version v1.2.0
#   sudo sh install.sh --deb ./winnux-uac_1.2.0_all.deb       install a local file
#   sudo sh install.sh --uninstall   (or --purge)
#
# The release pipeline fills in the Gitea server and repository below. Override with
# WINNUX_GITEA_URL / WINNUX_REPO, and set GITEA_TOKEN for a private repository.
set -eu

GITEA_URL=${WINNUX_GITEA_URL:-"@GITEA_URL@"}
REPO=${WINNUX_REPO:-"@GITEA_REPO@"}
PKG=winnux-uac

VERSION=latest
LOCAL_DEB=
ACTION=install

say()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mwarning:\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31merror:\033[0m %s\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
    case "$1" in
        --version) VERSION=${2:?--version needs a tag}; shift 2 ;;
        --deb) LOCAL_DEB=${2:?--deb needs a file}; shift 2 ;;
        --uninstall|--remove) ACTION=remove; shift ;;
        --purge) ACTION=purge; shift ;;
        -h|--help) sed -n '2,12p' "$0" 2>/dev/null || true; exit 0 ;;
        *) die "unknown option: $1" ;;
    esac
done

[ "$(id -u)" -eq 0 ] || die "run as root, e.g.:  curl -fsSL .../install.sh | sudo sh"
command -v apt-get >/dev/null 2>&1 && command -v dpkg >/dev/null 2>&1 \
    || die "this installer needs a Debian-based system (Ubuntu, Kubuntu, Mint, Debian, ...)"

if [ "$ACTION" != install ]; then
    if dpkg -s "$PKG" >/dev/null 2>&1; then
        say "Removing $PKG ($ACTION)"
        DEBIAN_FRONTEND=noninteractive apt-get "$ACTION" -y "$PKG"
        say "Done. Log out and back in to get your desktop's normal password dialog back."
    else
        say "$PKG is not installed."
    fi
    exit 0
fi

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT INT TERM

fetch() { # url dest
    if command -v curl >/dev/null 2>&1; then
        if [ -n "${GITEA_TOKEN:-}" ]; then
            curl -fsSL -H "Authorization: token $GITEA_TOKEN" -o "$2" "$1"
        else
            curl -fsSL -o "$2" "$1"
        fi
    elif command -v wget >/dev/null 2>&1; then
        if [ -n "${GITEA_TOKEN:-}" ]; then
            wget -q --header="Authorization: token $GITEA_TOKEN" -O "$2" "$1"
        else
            wget -q -O "$2" "$1"
        fi
    else
        die "need curl or wget"
    fi
}

if [ -n "$LOCAL_DEB" ]; then
    [ -f "$LOCAL_DEB" ] || die "no such file: $LOCAL_DEB"
    cp "$LOCAL_DEB" "$TMP/"
    DEB="$TMP/$(basename "$LOCAL_DEB")"
else
    case "$GITEA_URL$REPO" in
        *@*) die "this copy of install.sh does not know where to download from.
       Use the install.sh attached to a release, or set
       WINNUX_GITEA_URL=https://gitea.example.com WINNUX_REPO=owner/winnux-uac" ;;
    esac
    command -v python3 >/dev/null 2>&1 || apt-get install -y -qq python3 >/dev/null
    API="${GITEA_URL%/}/api/v1/repos/$REPO/releases"
    if [ "$VERSION" = latest ]; then
        say "Looking up the latest release of $REPO"
        fetch "$API/latest" "$TMP/release.json" || die "could not reach $API/latest"
    else
        say "Looking up release $VERSION of $REPO"
        fetch "$API/tags/$VERSION" "$TMP/release.json" || die "release $VERSION not found"
    fi
    # Print "<name> <url>" for every asset.
    python3 -I -c '
import json, sys
rel = json.load(open(sys.argv[1]))
print("#TAG", rel.get("tag_name", "?"))
for a in rel.get("assets", []):
    print(a["name"], a["browser_download_url"])
' "$TMP/release.json" > "$TMP/assets" || die "unexpected release data"
    TAG=$(sed -n 's/^#TAG //p' "$TMP/assets")
    DEB_LINE=$(grep -E "^(WinnuxUAC-Setup-[^ ]+|${PKG}_[^ ]+_all)\.deb " "$TMP/assets" | head -1 || true)
    [ -n "$DEB_LINE" ] || die "release $TAG has no .deb attached"
    DEB_NAME=${DEB_LINE%% *}
    say "Downloading $DEB_NAME ($TAG)"
    fetch "${DEB_LINE#* }" "$TMP/$DEB_NAME"
    DEB="$TMP/$DEB_NAME"

    SUMS_LINE=$(grep -E '^SHA256SUMS ' "$TMP/assets" | head -1 || true)
    if [ -n "$SUMS_LINE" ]; then
        fetch "${SUMS_LINE#* }" "$TMP/SHA256SUMS"
        (cd "$TMP" && grep " $DEB_NAME\$" SHA256SUMS | sha256sum -c --quiet -) \
            || die "checksum mismatch for $DEB_NAME - refusing to install"
        say "Checksum verified"
    else
        warn "release has no SHA256SUMS; skipping checksum verification"
    fi
fi

dpkg-deb --field "$DEB" Package 2>/dev/null | grep -qx "$PKG" || die "$DEB is not a $PKG package"
NEW=$(dpkg-deb --field "$DEB" Version)
if OLD=$(dpkg-query -W -f='${Version}' "$PKG" 2>/dev/null) && [ -n "$OLD" ]; then
    say "Upgrading $PKG $OLD -> $NEW"
else
    say "Installing $PKG $NEW"
fi

chmod 0644 "$DEB"
chmod 0755 "$TMP"   # let apt's sandbox user read the file
DEBIAN_FRONTEND=noninteractive apt-get install -y "$DEB"

if [ -d /run/systemd/system ]; then
    if systemctl is-active --quiet winnux-uacd.service; then
        say "Service winnux-uacd is running"
    else
        warn "winnux-uacd is not running yet: check  journalctl -u winnux-uacd"
    fi
fi

cat <<'EOF'

  Winnux UAC is installed.

  -> Log out and back in so your desktop uses the new prompt.
  -> Adjust it in "User Account Control Settings", or:  winnux-uac level --help
  -> Remove it with:  sudo sh install.sh --uninstall   (or: sudo apt remove winnux-uac)

EOF
