#!/bin/sh
set -eu
cd "$(dirname "$0")"
test "$(id -u)" = 0 || { echo "Run with sudo"; exit 1; }
command -v systemctl >/dev/null
/usr/bin/python3 -c 'import sys,yaml,sqlite3;assert sys.version_info >= (3,10)' || { echo "Install Python 3.10+ and python3-yaml first"; exit 1; }
name=logivelle-agent
getent group "$name" >/dev/null || groupadd --system "$name"
id "$name" >/dev/null 2>&1 || useradd --system -g "$name" --home-dir /var/lib/$name --shell /usr/sbin/nologin "$name"
install -d -m 755 /opt/$name
install -m 644 agent.py managed.py launcher.py /opt/$name/
install -d -m 750 -g "$name" /etc/$name
for file in config.yml agent.key; do
    if test -f "$file"; then
        install -m 640 -g "$name" "$file" "/etc/$name/$file"
    fi
    test -s "/etc/$name/$file" || { echo "Provide $file before installation"; exit 1; }
done
if test -f release.pub; then install -m 644 release.pub /etc/$name/release.pub; fi
install -m 644 "$name.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable "$name"
systemctl restart "$name"
systemctl is-active "$name"
