#!/usr/bin/env bash
# Usage : sudo ./unblock-alfa.sh
# Débloque l'Alfa RT3070 (148f:3070) quand elle reste "Network is down" après que
# l'autosuspend USB l'a mise en veille pendant un calibrage PersonaX (0 trame).
# 1) désactive l'autosuspend et remonte l'interface ; 2) si ça ne suffit pas,
# simule un débranchement/rebranchement (unbind/bind) sans toucher au câble.
set -euo pipefail

[[ $EUID -eq 0 ]] || { echo "À lancer avec sudo." >&2; exit 1; }

VID=148f
PID=3070

usb_dir=""
for d in /sys/bus/usb/devices/*; do
  [[ -r "$d/idVendor" && -r "$d/idProduct" ]] || continue
  if [[ "$(<"$d/idVendor")" == "$VID" && "$(<"$d/idProduct")" == "$PID" ]]; then
    usb_dir=$d
    break
  fi
done
[[ -n $usb_dir ]] || { echo "Alfa ($VID:$PID) introuvable sur le bus USB : débranchée ?" >&2; exit 1; }
usb_id=$(basename "$usb_dir")
echo "Alfa trouvée : $usb_id ($usb_dir)"

find_iface() {
  local real_usb_dir
  real_usb_dir=$(readlink -f "$usb_dir")
  for n in /sys/class/net/*; do
    iface=$(basename "$n")
    [[ -e "$n/device" ]] || continue
    [[ "$(readlink -f "$n/device")" == "$real_usb_dir"* ]] && { echo "$iface"; return 0; }
  done
  return 1
}

echo "Désactivation de l'autosuspend USB..."
echo on > "$usb_dir/power/control"

iface=$(find_iface) || { echo "Interface réseau introuvable pour $usb_id." >&2; exit 1; }
echo "Interface : $iface"
ip link set "$iface" up 2>&1 || true
sleep 1

if ip link show "$iface" | grep -q "state UP" && iw dev "$iface" info >/dev/null 2>&1; then
  echo "OK : $iface est up et répond."
  exit 0
fi

echo "Toujours bloquée : simulation d'un débranchement/rebranchement (unbind/bind)..."
echo "$usb_id" > /sys/bus/usb/drivers/usb/unbind
sleep 2
echo "$usb_id" > /sys/bus/usb/drivers/usb/bind

for _ in $(seq 10); do
  iface=$(find_iface) && break
  sleep 1
done
[[ -n "${iface:-}" ]] || { echo "L'Alfa n'est pas revenue après le rebind." >&2; exit 1; }

echo on > "$usb_dir/power/control"
ip link set "$iface" up
sleep 1

if ip link show "$iface" | grep -q "state UP" && iw dev "$iface" info >/dev/null 2>&1; then
  echo "OK après rebind : $iface est up et répond."
else
  echo "Toujours KO : débranche/rebranche physiquement l'Alfa." >&2
  exit 1
fi
