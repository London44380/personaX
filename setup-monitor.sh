#!/usr/bin/env bash
# Usage: sudo ./setup-monitor.sh up   <iface> <ssid> [channel]
#        sudo ./setup-monitor.sh down <iface>
set -euo pipefail

[[ $EUID -eq 0 ]] || { echo "Run with sudo." >&2; exit 1; }
action=${1:-}; iface=${2:-}
[[ -n $action && -n $iface ]] || { sed -n '2,3p' "$0" >&2; exit 1; }

case $action in
  down)
    ip link set "$iface" down
    iw dev "$iface" set type managed
    nmcli dev set "$iface" managed yes 2>/dev/null || true
    echo "$iface back to managed mode."
    ;;
  up)
    ssid=${3:-}; chan=${4:-}
    [[ -n $ssid ]] || { echo "SSID required." >&2; exit 1; }

    if ! ip link show "$iface" >/dev/null 2>&1; then
      echo "$iface missing: re-binding the rtl8xxxu driver..."
      for d in /sys/bus/usb/drivers/rtl8xxxu/[0-9]*:*; do
        [[ -e $d ]] || continue
        b=$(basename "$d")
        echo "$b" > /sys/bus/usb/drivers/rtl8xxxu/unbind
        sleep 1
        echo "$b" > /sys/bus/usb/drivers/rtl8xxxu/bind
      done
      sleep 4
      ip link show "$iface" >/dev/null 2>&1 || { echo "$iface still missing (unplug/replug the dongle)." >&2; exit 1; }
    fi

    if [[ -z $chan ]]; then
      phy=$(iw dev "$iface" info | awk '/wiphy/ {print "phy"$2}')
      supported=$(iw phy "$phy" info | grep -v disabled | sed -n 's/.*\* [0-9.]* MHz \[\([0-9]*\)\].*/\1/p')
      while read -r c; do
        if grep -qx "$c" <<<"$supported"; then chan=$c; break; fi
      done < <(nmcli -t -f SSID,CHAN dev wifi list --rescan yes | awk -F: -v s="$ssid" '$1==s {print $2}')
      [[ -n $chan ]] || { echo "Channel not found for '$ssid': pass it as the 4th argument." >&2; exit 1; }
    fi

    nmcli dev set "$iface" managed no 2>/dev/null || true
    ip link set "$iface" down
    iw dev "$iface" set type monitor
    ip link set "$iface" up
    iw dev "$iface" set channel "$chan"
    echo "$iface in monitor mode, channel $chan."
    ;;
  *) echo "Unknown action: $action" >&2; exit 1 ;;
esac
