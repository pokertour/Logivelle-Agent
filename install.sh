#!/bin/sh
set -eu
cd "$(dirname "$0")"
umask 077
base=https://raw.githubusercontent.com/pokertour/Logivelle-Agent/v0.15.1
cleanup() {
    unit=/etc/systemd/system/logivelle-agent.service
    code=/opt/logivelle-agent
    if [ -L "$code" ] || [ -L "$unit" ]; then
        echo "Unexpected symlink. Inspect $code and $unit first." >&2
        exit 1
    fi
    if [ -f "$unit" ]; then
        grep -q '^ExecStart=.* /opt/logivelle-agent/' "$unit" || {
            echo "Unrecognized service. Review $unit before cleanup." >&2
            exit 1
        }
        systemctl disable --now logivelle-agent.service
        rm -f -- "$unit"
    elif systemctl is-active --quiet logivelle-agent.service; then
        echo "Agent running from another unit. Stop it first." >&2
        exit 1
    fi
    systemctl daemon-reload
    rm -f -- "$code/LICENSE" "$code/agent.py" "$code/managed.py" "$code/launcher.py" "$code/gh" "$code/trusted-root.jsonl"
    if [ -d "$code" ]; then
        rmdir "$code" 2>/dev/null || echo "Additional files kept in $code"
    fi
    echo "Cleanup complete. Preserved configuration, keys, service account, runtime and buffered logs."
}

case "$#:$*" in
    0:|1:--prepare|2:--prepare" "*) ;;
    1:--cleanup)
        test "$(id -u)" = 0 || { echo "Run with sudo"; exit 1; }
        command -v systemctl >/dev/null
        cleanup
        exit 0 ;;
    *) echo "Usage: sh install.sh [--prepare [URL]|--cleanup]" >&2; exit 2 ;;
esac

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
fetch() {
    if [ -f "$1" ]; then
        cp -- "$1" "$tmp/$1"
    else
        wget -q --https-only -O "$tmp/$1" "$base/$1" || { echo "Download failed: $1" >&2; exit 1; }
    fi
    printf '%s  %s\n' "$2" "$tmp/$1" | sha256sum -c -
}
if [ "${1:-}" = --prepare ]; then
    test ! -e config.yml || { echo "config.yml exists"; exit 1; }
    if [ "$#" = 2 ]; then
        python3 - "$2" <<'PYURL'
import json, sys, urllib.parse
url = sys.argv[1].rstrip("/")
parsed = urllib.parse.urlsplit(url)
if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username is not None or parsed.query or parsed.fragment or any(c.isspace() for c in url):
    sys.exit("Invalid Logivelle URL")
with open("config.yml", "x") as f:
    json.dump({"mode":"central","server":{"url":url,"token_file":"/etc/logivelle-agent/agent.key"}}, f)
PYURL
        exit 0
    fi
    fetch config.example.yml dc1807507d997e2e599cf9e9b89b2e4b7db11f20d121018840d638151b6d57af
    install -m 600 "$tmp/config.example.yml" config.yml
    exit 0
fi
test "$(id -u)" = 0 || { echo "Run with sudo"; exit 1; }
command -v systemctl >/dev/null
/usr/bin/python3 -c 'import sys,yaml,sqlite3,cryptography;assert sys.version_info >= (3,10)' || { echo "Install Python 3.10+ and python3-yaml python3-cryptography first"; exit 1; }
fetch verifier.sh db680314346659cc430d3ec2476e3619ff7b4f2c2c1b1ce4107cd08ada9dca92
fetch trusted-root.jsonl b751601b8a079b8cbacff365715fa4f4dd769f90aed105cf517debc3903fcd91
fetch LICENSE b5439584b8c691e19558612eeab29d82a790e42dcd6d0a38ff5e982b771d9e17
fetch agent.py c6f52e0db883e0fa789fe12e7e3224fbd0d316e5d4615fa8147c32d9841a9988
fetch managed.py ad399b527ae8f4e6998641f8fd9e95f56aa542c9ba5eb14f88e1b1e7ad7c64b1
fetch launcher.py 90b0a220bfb5bb30417c84ef3b2810c70c9eefb6e8662b54d6eae9fc60a89c68
fetch logivelle-agent.service bd47f28ce039bb959ccee29390865b4ddcdb3271f436675b9619fc056ead0299
fetch config.example.yml dc1807507d997e2e599cf9e9b89b2e4b7db11f20d121018840d638151b6d57af
if [ ! -s config.yml ] && [ ! -s /etc/logivelle-agent/config.yml ]; then
    install -m 600 "$tmp/config.example.yml" config.yml
    echo "Edit config.yml (server.url), save the agent key in agent.key, then run sudo sh install.sh again."
    exit 0
fi
if [ ! -s agent.key ] && [ ! -s /etc/logivelle-agent/agent.key ]; then
    echo 'Missing agent.key. Save the one-time agent key in this directory (mode 0600).' >&2
    exit 1
fi
credential=agent.key
[ -s "$credential" ] || credential=/etc/logivelle-agent/agent.key
if grep -q "^lv_hybrid_" "$credential" && ! /usr/bin/openssl list -signature-algorithms | grep -q ML-DSA-65; then
    echo "Hybrid enrollment requires OpenSSL 3.5+ with ML-DSA-65. Use the Docker image or upgrade OpenSSL." >&2
    exit 1
fi
sh "$tmp/verifier.sh" "$tmp"
name=logivelle-agent
getent group "$name" >/dev/null || groupadd --system "$name"
id "$name" >/dev/null 2>&1 || useradd --system -g "$name" --home-dir /var/lib/$name --shell /usr/sbin/nologin "$name"
install -d -m 755 /opt/$name
install -m 755 "$tmp/gh" /opt/$name/gh
install -m 644 "$tmp/LICENSE" "$tmp/trusted-root.jsonl" "$tmp/agent.py" "$tmp/managed.py" "$tmp/launcher.py" /opt/$name/
install -d -m 750 -g "$name" /etc/$name
for file in config.yml agent.key; do
    if test -f "$file"; then
        install -m 640 -g "$name" "$file" "/etc/$name/$file"
    fi
    test -s "/etc/$name/$file" || { echo "Provide $file before installation"; exit 1; }
done
install -m 644 "$tmp/$name.service" /etc/systemd/system/
if /usr/bin/python3 -c 'import yaml; c=yaml.safe_load(open("/etc/logivelle-agent/config.yml")); exit(c.get("mode")!="central" and not any(s["type"]=="journald" for s in c.get("sources",[])))'; then
    if ! id -nG "$name" | tr ' ' '\n' | grep -qx systemd-journal; then
        echo "Journald needs read access. If authorized, run: sudo usermod -aG systemd-journal $name && sudo systemctl restart $name" >&2
    fi
fi
systemctl daemon-reload
systemctl enable "$name"
systemctl restart "$name"
systemctl is-active "$name"
