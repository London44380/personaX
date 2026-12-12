#!/usr/bin/env bash
# Usage: sudo ./install-service.sh install | uninstall
# Copies the tool into /opt/rssi-presence (owned by root: the user's home may be
# encrypted and user-writable) then enables the service at boot.
set -euo pipefail

[[ $EUID -eq 0 ]] || { echo "Run with sudo." >&2; exit 1; }
src=$(cd "$(dirname "$0")" && pwd)
dst=/opt/rssi-presence
unit=/etc/systemd/system/rssi-presence.service

case ${1:-} in
  install)
    owner=${SUDO_USER:-}
    [[ -n $owner ]] || { echo "SUDO_USER is not set: run via sudo from your own session." >&2; exit 1; }
    scapy_dir=$(sudo -u "$owner" python3 -c 'import scapy,os;print(os.path.dirname(scapy.__file__))')
    [[ -d $scapy_dir ]] || { echo "scapy not found." >&2; exit 1; }

    if [[ -d $dst ]]; then
      echo "Differences with the already-installed copy (source <-> $dst):"
      diff -rq --exclude=__pycache__ --exclude=lib --exclude='test_*' --exclude='*.sh' --exclude='*.service' "$src" "$dst" || true
    fi
    install -d -m 755 -o root -g root "$dst" "$dst/lib"
    for f in rssi_presence.py control.py webui.py index.html label_report.py; do
      install -m 644 -o root -g root "$src/$f" "$dst/$f"
    done
    rm -rf "$dst/lib/scapy"
    cp -r "$scapy_dir" "$dst/lib/scapy"
    find "$dst/lib" -name __pycache__ -prune -exec rm -rf {} +
    chown -R root:root "$dst"; chmod -R go-w "$dst"

    PYTHONPATH=$dst/lib python3 -I -c 'import sys; sys.path.insert(0, "'"$dst"'/lib"); import scapy; print("scapy copied:", scapy.__file__)'
    install -m 644 -o root -g root "$src/rssi-presence.service" "$unit"
    systemctl daemon-reload
    systemctl enable rssi-presence.service
    systemctl restart rssi-presence.service
    sleep 2
    systemctl --no-pager --lines=8 status rssi-presence.service || true
    echo "Interface: http://127.0.0.1:8765/"
    ;;
  uninstall)
    systemctl disable --now rssi-presence.service 2>/dev/null || true
    rm -f "$unit"
    systemctl daemon-reload
    rm -rf "$dst"
    echo "Service removed. Saved state remains in /var/lib/rssi-presence (delete it if you want)."
    ;;
  *) sed -n '2p' "$0" >&2; exit 1 ;;
esac
