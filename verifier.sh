#!/bin/sh
# Install a private, checksum-pinned verifier, never a system-wide CLI.
set -eu
case "$(uname -m)" in
    x86_64) arch=amd64; digest=09e70fd99387e52be0194131aafbac111d3404970ccc0a936f77654bba5f691e ;;
    aarch64|arm64) arch=arm64; digest=46bb1b078dc84ce817b6a14dc1eeb3e1d7c7e6c16f61a84b73ed8a2f4466df02 ;;
    *) echo "Unsupported verifier architecture" >&2; exit 1 ;;
esac
archive=gh_2.108.0_linux_$arch
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
wget -q --https-only -O "$tmp/cli.tar.gz" "https://github.com/cli/cli/releases/download/v2.108.0/$archive.tar.gz"
printf '%s  %s\n' "$digest" "$tmp/cli.tar.gz" | sha256sum -c -
tar -xzf "$tmp/cli.tar.gz" -C "$tmp" "$archive/bin/gh"
install -m 755 "$tmp/$archive/bin/gh" "$1/gh"
