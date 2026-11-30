#!/bin/sh
# Wrap the plain LICENSE into a Debian machine-readable copyright file.
#   make-copyright.sh <package-name> <LICENSE>  > copyright
set -eu
printf 'Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/\nUpstream-Name: %s\n\nFiles: *\nCopyright: 2026 VictoriOS contributors\nLicense: MIT\n' "$1"
sed -n '/^Permission/,$p' "$2" | sed -e 's/^$/./' -e 's/^/ /'
