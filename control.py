import ipaddress
import re
import subprocess
from pathlib import Path

PING_INTERVAL = "0.05"
NET_BASE = Path("/sys/class/net")


def valid_ping_target(ip):
    a = ipaddress.ip_address(str(ip).strip())
    if a.version != 4 or not a.is_private or a.is_loopback or a.is_link_local \
            or a.is_multicast or a.is_unspecified:
        raise ValueError("adresse IPv4 du réseau local attendue")
    return str(a)


def start_ping(ip):
    return subprocess.Popen(["ping", "-n", "-q", "-i", PING_INTERVAL, valid_ping_target(ip)],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)


def stop_proc(proc):
    proc.terminate()
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def _run(cmd, timeout=20):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def parse_scan(text):
    nets = []
    for line in text.splitlines():
        f = [re.sub(r"\\(.)", r"\1", p) for p in re.split(r"(?<!\\):", line)]
        if len(f) < 5 or not f[0]:
            continue
        ssid, bssid, chan, sig, sec = f[:5]
        try:
            chan, sig = int(chan), int(sig)
        except ValueError:
            continue
        nets.append({"ssid": ssid, "bssid": bssid.lower(), "chan": chan, "signal": sig,
                     "band": "2,4 GHz" if chan <= 14 else "5 GHz", "secure": sec not in ("", "--")})
    nets.sort(key=lambda n: -n["signal"])
    return nets


def parse_iw_dev(text):
    res, phy = [], None
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("phy#"):
            phy = "phy" + s.split("#")[1]
        elif s.startswith("Interface "):
            res.append({"name": s.split()[1], "phy": phy, "type": "?"})
        elif s.startswith("type ") and res:
            res[-1]["type"] = s.split()[1]
    return res


def parse_channels(text):
    chans = set()
    for m in re.finditer(r"\* [\d.]+ MHz \[(\d+)\](.*)", text):
        if "disabled" not in m.group(2):
            chans.add(int(m.group(1)))
    return sorted(chans)


def parse_bfi_capable(text):
    """Does this phy expose VHT (Wi-Fi 5) or HE (Wi-Fi 6) capabilities? Needed to actually receive
    beamforming feedback (BFI, action categories 21/30): a 5 GHz-capable adapter without VHT/HE
    support has the channels but not the capability."""
    return "VHT Capabilities" in text or "HE Iftypes" in text or "HE MAC Capabilities" in text


def scan_networks():
    r = _run(["nmcli", "-t", "-f", "SSID,BSSID,CHAN,SIGNAL,SECURITY", "dev", "wifi", "list", "--rescan", "yes"], 40)
    if r.returncode:
        raise RuntimeError(r.stderr.strip() or "nmcli a échoué")
    return parse_scan(r.stdout)


def list_ifaces():
    ifaces = parse_iw_dev(_run(["iw", "dev"]).stdout)
    cache = {}
    for i in ifaces:
        if i["phy"] not in cache:
            info = _run(["iw", "phy", i["phy"], "info"]).stdout
            cache[i["phy"]] = (parse_channels(info), parse_bfi_capable(info))
        i["channels"], i["bfi_capable"] = cache[i["phy"]]
    return ifaces


def is_connected(iface):
    r = _run(["nmcli", "-t", "-f", "DEVICE,STATE", "dev"])
    return any(line.split(":")[0] == iface and line.split(":")[1].startswith("connected")
               for line in r.stdout.splitlines() if ":" in line)


def _step(cmd):
    r = _run(cmd)
    if r.returncode:
        raise RuntimeError(f"{' '.join(cmd)} : {r.stderr.strip() or 'échec'}")


def disable_usb_autosuspend(iface, net_base=NET_BASE):
    """Some USB Wi-Fi adapters (the Alfa RT3070, already worked around for the same reason in
    wifi-iso.sh's usb_nosleep()) go idle in monitor mode (near-zero traffic during calibration) and
    get wedged by USB autosuspend : every later ip/iw call then fails with OSError ENETDOWN until
    replugged. Best-effort and silent : no-op for a non-USB (e.g. PCI) interface."""
    try:
        ctrl = (net_base / iface / "device").resolve().parent / "power" / "control"
        if ctrl.exists():
            ctrl.write_text("on")
    except OSError:
        pass


def set_monitor(iface, chan):
    disable_usb_autosuspend(iface)
    _run(["nmcli", "dev", "set", iface, "managed", "no"])
    _step(["ip", "link", "set", iface, "down"])
    _step(["iw", "dev", iface, "set", "type", "monitor"])
    _step(["ip", "link", "set", iface, "up"])
    _step(["iw", "dev", iface, "set", "channel", str(chan)])


def restore_managed(iface):
    _run(["ip", "link", "set", iface, "down"])
    _run(["iw", "dev", iface, "set", "type", "managed"])
    _run(["nmcli", "dev", "set", iface, "managed", "yes"])
    _run(["ip", "link", "set", iface, "up"])
