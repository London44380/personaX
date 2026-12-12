#!/usr/bin/env python3
"""Wi-Fi RSSI motion detector (monitor mode), on YOUR OWN access point.

Detection: CUSUM on the log-variance of 1 s blocks, threshold set by a target
mean time between false alarms (ARL0). Spectral view: Lomb-Scargle periodogram
over the last 60 seconds.
"""
import argparse
import csv
import json
import math
import os
import secrets
import statistics
import sys
import tempfile
import threading
import time
from collections import deque

KIND_OTHER, KIND_DATA, KIND_RETRY = 0, 1, 2
MIN_DATA_FRAMES = 10
# (k, ARL0) : k = moitié du décalage à détecter (en écarts-types), ARL0 = durée moyenne (s) entre fausses alertes
SENSITIVITY = {"low": (1.5, 86400.0), "normal": (1.0, 3600.0), "high": (0.75, 600.0)}
QUANT_VAR = 1 / 12  # variance du bruit d'arrondi du RSSI entier (uniforme sur 1 dB)
S0_MIN = 0.25
V_MIN = 0.15
BLOCK_MIN = 5
SPEC_WINDOW = 60.0
SPEC_MIN_SPAN = 15.0
BFI_WINDOW = 60.0     # fenêtre glissante (s) pour les trames de retour de formation de faisceau (BFI)
BFI_RATE_SPAN = 5.0   # fenêtre (s) sur laquelle le débit BFI affiché est moyenné
BFI_CLIENT_TTL = 10.0 # un client est considéré « actif » s'il a parlé dans les N dernières secondes
SPEC_BIN = 0.1
SPEC_FREQS = [0.1 * 50.0 ** (i / 47) for i in range(48)]  # 0,1 à 5 Hz, échelle log
RESP_BAND = (0.1, 0.6)


def _percentile(sorted_vals, p):
    pos = p * (len(sorted_vals) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def siegmund_arl0(k, h):
    """ARL0 approchée d'un CUSUM unilatéral (observations N(0,1)), Siegmund 1985."""
    b = h + 1.166
    return (math.exp(2 * k * b) - 2 * k * b - 1) / (2 * k * k)


def cusum_threshold(k, arl0):
    hi = 1.0
    while siegmund_arl0(k, hi) < arl0:
        hi *= 2
    lo = 0.0
    for _ in range(60):
        mid = (lo + hi) / 2
        if siegmund_arl0(k, mid) < arl0:
            lo = mid
        else:
            hi = mid
    return hi


def bin_samples(samples, width=SPEC_BIN):
    bins = {}
    for t, r in samples:
        e = bins.setdefault(int(t // width), [0.0, 0.0, 0])
        e[0] += t
        e[1] += r
        e[2] += 1
    ts, ys = [], []
    for b in sorted(bins):
        s, r, c = bins[b]
        ts.append(s / c)
        ys.append(r / c)
    return ts, ys


def lomb_scargle(ts, ys, freqs):
    """Périodogramme de Lomb-Scargle normalisé (Scargle 1982) : ~Exp(1) sous bruit blanc."""
    n = len(ts)
    if n < 8:
        return [0.0] * len(freqs)
    tbar, ybar = sum(ts) / n, sum(ys) / n
    stt = sum((t - tbar) ** 2 for t in ts)
    slope = sum((t - tbar) * (v - ybar) for t, v in zip(ts, ys)) / stt if stt > 0 else 0.0
    y = [v - ybar - slope * (t - tbar) for t, v in zip(ts, ys)]
    var = sum(v * v for v in y) / (n - 1)
    if var <= 1e-12:
        return [0.0] * len(freqs)
    out = []
    for f in freqs:
        w = 2 * math.pi * f
        sn = [math.sin(w * t) for t in ts]
        cs = [math.cos(w * t) for t in ts]
        s2 = 2 * sum(a * b for a, b in zip(sn, cs))
        c2 = sum(2 * b * b - 1 for b in cs)
        tau = math.atan2(s2, c2) / (2 * w)
        ct, st = math.cos(w * tau), math.sin(w * tau)
        yc = ysn = cc = ss = 0.0
        for yi, a, b in zip(y, sn, cs):
            cw = b * ct + a * st
            sw = a * ct - b * st
            yc += yi * cw
            ysn += yi * sw
            cc += cw * cw
            ss += sw * sw
        p = 0.5 * ((yc * yc / cc if cc > 1e-12 else 0.0) + (ysn * ysn / ss if ss > 1e-12 else 0.0)) / var
        out.append(p)
    return out


def slow_peak(power, span):
    """Plus fort pic de la bande lente ; fap = probabilité qu'un bruit blanc fasse aussi bien."""
    lo, hi = RESP_BAND
    idx = [i for i, f in enumerate(SPEC_FREQS) if lo <= f <= hi]
    i = max(idx, key=lambda j: power[j])
    m = max(1.0, (hi - lo) * span)
    return SPEC_FREQS[i], power[i], min(1.0, m * math.exp(-power[i]))


class PresenceDetector:
    def __init__(self, window=5.0, calib_secs=30.0, k=1.0, arl0=3600.0, min_samples=15,
                 adapt_secs=1800.0, spec_every=2.0):
        self.window = window
        self.calib_secs = calib_secs
        self.k = k
        self.arl0 = arl0
        self._h_cache = {}
        self.h = self._h_for(1.0)
        self._block_end = None
        self.min_samples = min_samples
        self.adapt_secs = adapt_secs
        self.spec_every = spec_every
        self.samples = deque()
        self.long = deque()
        self.lock = threading.Lock()
        self.history = deque()
        self.calib_start = None
        self.S = 0.0
        self.state = "CALIB"
        self.mu0 = self.s0 = self.on_thr = None
        self._spec_at = None
        self._spec = None
        self._resp = None

    def _h_for(self, block_secs):
        # ARL0 est en secondes, le CUSUM avance d'un pas par bloc
        if block_secs not in self._h_cache:
            self._h_cache[block_secs] = cusum_threshold(self.k, self.arl0 / block_secs)
        return self._h_cache[block_secs]

    def feed(self, t, rssi, kind=KIND_OTHER):
        with self.lock:
            self.samples.append((t, rssi, kind))
            self.long.append((t, rssi))

    def _update_spectrum(self, long_snap, now):
        self._spec_at = now
        if not long_snap or long_snap[-1][0] - long_snap[0][0] < SPEC_MIN_SPAN:
            return
        ts, ys = bin_samples(long_snap)
        power = lomb_scargle(ts, ys, SPEC_FREQS)
        span = ts[-1] - ts[0]
        self._spec = [round(p, 2) for p in power]
        hz, z, fap = slow_peak(power, span)
        self._resp = {"hz": hz, "z": z, "fap": fap} if fap < 0.01 else None

    def evaluate(self, now):
        with self.lock:
            while self.samples and now - self.samples[0][0] > self.window:
                self.samples.popleft()
            while self.long and now - self.long[0][0] > SPEC_WINDOW:
                self.long.popleft()
            snap = list(self.samples)
            # blocs d'1 s si le débit est bon, sinon 2 s (≥ ~18 valeurs : le log-variance reste ~gaussien)
            block_secs = 1.0 if len(snap) / self.window >= 18 else 2.0
            blk = None
            if self._block_end is None:
                self._block_end = now
            elif now - self._block_end >= block_secs - 1e-9:
                blk = [r for t, r in self.long if self._block_end < t <= now]
                self._block_end = now
            due = self.spec_every is not None and (self._spec_at is None or now - self._spec_at >= self.spec_every)
            long_snap = list(self.long) if due else None
        values = [r for _, r, _ in snap]
        data = [k for _, _, k in snap if k != KIND_OTHER]
        extra = {"fps": len(values) / self.window,
                 "retry": data.count(KIND_RETRY) / len(data) if len(data) >= MIN_DATA_FRAMES else None}
        if due:
            self._update_spectrum(long_snap, now)
        extra["spec"] = self._spec
        if len(values) < self.min_samples:
            return {"n": len(values), "mean": None, "std": None, "state": "NO-DATA", **extra,
                    "resp": None, "cusum": None}
        mean = statistics.fmean(values)
        std = statistics.pstdev(values)

        updated, y = False, 0.0
        self.h = self._h_for(block_secs)
        if blk is not None and len(blk) >= BLOCK_MIN:
            y = math.log(statistics.pvariance(blk) + QUANT_VAR)
            self.history.append((now, y))
            updated = True
        while self.history and now - self.history[0][0] > self.adapt_secs:
            self.history.popleft()
        if self.calib_start is None:
            self.calib_start = now
        if now - self.calib_start < self.calib_secs or not self.history:
            return {"n": len(values), "mean": mean, "std": std, "state": "CALIB",
                    "progress": now - self.calib_start, **extra, "resp": None, "cusum": None}

        # Le repos forme le bas de la distribution : P25 = niveau de repos, (P25-P5) ≈ 0,97 sigma.
        ys = sorted(v for _, v in self.history)
        p25, p5 = _percentile(ys, 0.25), _percentile(ys, 0.05)
        self.s0 = max(S0_MIN, (p25 - p5) / 0.971)
        self.mu0 = max(p25 + 0.674 * self.s0, math.log(V_MIN + QUANT_VAR))
        self.on_thr = math.sqrt(max(0.0, math.exp(self.mu0 + 2 * self.k * self.s0) - QUANT_VAR))
        if updated:
            z = (y - self.mu0) / self.s0
            self.S = min(2 * self.h, max(0.0, self.S + z - self.k))
        if self.state == "CALIB":
            self.state = "EMPTY"
        if self.state == "EMPTY" and self.S > self.h:
            self.state = "PRESENT"
        elif self.state == "PRESENT" and self.S < self.h / 2:
            self.state, self.S = "EMPTY", 0.0
        return {"n": len(values), "mean": mean, "std": std, "state": self.state, **extra,
                "resp": self._resp if self.state == "EMPTY" else None, "cusum": self.S / self.h}


def frame_kind(dot11_type, fcfield):
    if dot11_type != 2:
        return KIND_OTHER
    return KIND_RETRY if fcfield & 0x08 else KIND_DATA


def ssid_of(pkt, Dot11Elt):
    elt = pkt.getlayer(Dot11Elt)
    if elt is not None and elt.ID == 0:
        return elt.info.decode(errors="replace")
    return None


class _Stop:
    def __init__(self, fn):
        self.stop = fn


class BfiTally:
    """Compte, pour TON point d'accès, les trames de retour de formation de faisceau (BFI, catégories
    d'action VHT=21 / HE=30) envoyées par tes clients Wi-Fi 5/6 vers la box. Observation seule, en lecture :
    ne modifie rien, n'estime ni pose ni position. Fenêtre glissante de BFI_WINDOW secondes."""

    def __init__(self, window=BFI_WINDOW):
        self.lock = threading.Lock()
        self.window = window
        self.events = deque()   # (t_monotonic, client_tronque, "VHT"|"HE")
        self.clients = {}       # client_tronque -> dernier t vu

    def _purge(self, now):
        # appelé avec self.lock déjà tenu : par un vrai évènement (add) OU par le simple écoulement du
        # temps (stats), sinon un BFI qui s'arrête laisserait `total` figé au lieu de redescendre à 0.
        cutoff = now - self.window
        while self.events and self.events[0][0] < cutoff:
            self.events.popleft()
        for k in [k for k, seen in self.clients.items() if seen < cutoff]:
            del self.clients[k]

    def add(self, t, client, kind):
        c = (client or "?")[-8:]
        with self.lock:
            self.events.append((t, c, kind))
            self.clients[c] = t
            self._purge(t)

    def stats(self, now=None):
        now = time.monotonic() if now is None else now
        with self.lock:
            self._purge(now)
            cutoff_rate = now - BFI_RATE_SPAN
            n_recent = sum(1 for t, _, _ in self.events if t >= cutoff_rate)
            vht = sum(1 for _, _, k in self.events if k == "VHT")
            he = sum(1 for _, _, k in self.events if k == "HE")
            active = sorted(c for c, seen in self.clients.items() if now - seen <= BFI_CLIENT_TTL)
            return {"rate": round(n_recent / BFI_RATE_SPAN, 1), "total": len(self.events),
                    "vht": vht, "he": he, "clients": active}


def demo_source(det, calib, bfi=None):
    import random
    ev = threading.Event()

    def run():
        rng, t0 = random.Random(), time.monotonic()
        next_bfi = t0
        while not ev.is_set():
            t = time.monotonic()
            el = t - t0 - calib - 5
            moving = el > 0 and el % 40 < 15
            kind = KIND_OTHER if rng.random() < 0.3 else (
                KIND_RETRY if rng.random() < (0.25 if moving else 0.04) else KIND_DATA)
            slow = 0.8 * math.sin(2 * math.pi * 0.27 * t)  # composante lente simulée
            det.feed(t, round(-50 + slow + rng.gauss(0, 3.0 if moving else 0.5)), kind)
            if bfi is not None and t >= next_bfi:
                # BFI simulé : clairement marqué « DÉMO » par la page, pas une vraie mesure
                bfi.add(t, "demodemo01" if rng.random() < 0.7 else "demodemo02",
                        "HE" if rng.random() < 0.5 else "VHT")
                next_bfi = t + rng.uniform(0.03, 0.25)
            time.sleep(0.04)

    threading.Thread(target=run, daemon=True).start()
    return _Stop(ev.set)


def start_sniffer(iface, bssid, ssid, det, bfi=None):
    from scapy.all import AsyncSniffer
    from scapy.layers.dot11 import Dot11, Dot11Beacon, Dot11Elt, RadioTap

    target = {"bssid": bssid.lower() if bssid else None}

    def handle(pkt):
        if not pkt.haslayer(Dot11):
            return
        d = pkt[Dot11]
        if target["bssid"] is None:
            if pkt.haslayer(Dot11Beacon) and ssid_of(pkt, Dot11Elt) == ssid and d.addr2:
                target["bssid"] = d.addr2.lower()
                print(f"AP locked: {target['bssid']}", flush=True)
            return
        bssid_now = target["bssid"]
        # RSSI : trames envoyées PAR la box (descendant), comme avant.
        if (d.addr2 or "").lower() == bssid_now and pkt.haslayer(RadioTap):
            rssi = getattr(pkt[RadioTap], "dBm_AntSignal", None)
            if rssi is not None:
                det.feed(time.monotonic(), rssi, frame_kind(d.type, int(d.FCfield)))
        # BFI : trames d'action envoyées PAR un client VERS la box (montant) ; catégorie VHT=21 / HE=30.
        # Indépendant du filtre RSSI ci-dessus (adresses inversées) : jamais de retour anticipé avant ce test.
        if bfi is not None and d.type == 0 and d.subtype in (13, 14) and (d.addr1 or "").lower() == bssid_now:
            body = bytes(d.payload)
            if len(body) >= 2 and body[0] in (21, 30):
                bfi.add(time.monotonic(), (d.addr2 or "").lower(), "VHT" if body[0] == 21 else "HE")

    sniffer = AsyncSniffer(iface=iface, prn=handle, store=False)
    sniffer.start()
    return sniffer


class Session:
    def __init__(self, demo, calib, window):
        self.demo, self.calib, self.window = demo, calib, window
        self.det = None
        self.bfi = None
        self.cfg = None
        self._src = None
        self._restore = None
        self._ping = None
        self.lock = threading.Lock()

    def start(self, cfg, sens="normal"):
        k, arl0 = SENSITIVITY[sens]
        with self.lock:
            self._stop()
            det = PresenceDetector(window=self.window, calib_secs=self.calib, k=k, arl0=arl0)
            bfi = BfiTally()
            if self.demo:
                src = demo_source(det, self.calib, bfi)
            else:
                if cfg.get("chan") is not None:
                    import control
                    control.set_monitor(cfg["iface"], cfg["chan"])
                    self._restore = cfg["iface"]
                src = start_sniffer(cfg["iface"], cfg.get("bssid"), cfg.get("ssid"), det, bfi)
                if cfg.get("ping"):
                    import control
                    self._ping = control.start_ping(cfg["ping"])
            self.det, self.bfi, self.cfg, self._src = det, bfi, {**cfg, "sens": sens}, src

    def stop(self):
        with self.lock:
            self._stop()

    def _stop(self):
        if self._ping:
            import control
            control.stop_proc(self._ping)
            self._ping = None
        if self._src:
            self._src.stop()
        if self._restore:
            import control
            control.restore_managed(self._restore)
        self.det = self.bfi = self.cfg = self._src = self._restore = None


class StateStore:
    def __init__(self, path):
        self.path = path

    def load(self):
        if not self.path:
            return None
        try:
            with open(self.path) as f:
                d = json.load(f)
            cfg = d["cfg"]
            if all(isinstance(cfg.get(k), (str, int)) for k in ("iface", "bssid", "ssid", "chan")) \
                    and d.get("sens", "normal") in SENSITIVITY:
                if cfg.get("ping") is not None:
                    import control
                    cfg["ping"] = control.valid_ping_target(cfg["ping"])
                return d
        except (OSError, ValueError, KeyError, AttributeError):
            pass
        return None

    def save(self, cfg, sens):
        if not self.path:
            return
        keep = {k: cfg[k] for k in ("iface", "bssid", "ssid", "chan")}
        keep["ping"] = cfg.get("ping")
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"cfg": keep, "sens": sens}, f)
        os.replace(tmp, self.path)

    def clear(self):
        if self.path:
            try:
                os.remove(self.path)
            except FileNotFoundError:
                pass


def resume(session, wanted):
    iface = wanted["cfg"]["iface"]
    if not os.path.exists(f"/sys/class/net/{iface}"):
        return False
    cfg = dict(wanted["cfg"])
    import control
    try:
        for n in control.scan_networks():
            if n["bssid"] == cfg["bssid"]:
                cfg["chan"] = n["chan"]
                break
    except Exception:
        pass
    session.start(cfg, wanted.get("sens", "normal"))
    return True


class Labeler:
    NAMES = ("vide", "mouvement")
    MAX_SECS = 1800
    MAX_BYTES = 20_000_000
    HEADER = ["ts_epoch", "label", "state", "cusum", "std", "mean", "fps", "retry"]

    def __init__(self, path):
        self.path = path
        self.name = None
        self.since = None

    def set(self, name):
        self.name = name
        self.since = time.time() if name else None

    def status(self):
        if not self.name:
            return None
        return {"name": self.name, "secs": int(time.time() - self.since)}

    def record(self, r):
        if not self.name or not self.path:
            return
        now = time.time()
        if now - self.since > self.MAX_SECS or (os.path.exists(self.path) and os.path.getsize(self.path) > self.MAX_BYTES):
            self.set(None)
            return
        new = not os.path.exists(self.path)
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(self.HEADER)
            fmt = lambda v, n: "" if v is None else f"{v:.{n}f}"
            w.writerow([f"{now:.1f}", self.name, r["state"], fmt(r.get("cusum"), 3), fmt(r.get("std"), 3),
                        fmt(r.get("mean"), 2), fmt(r.get("fps"), 1), fmt(r.get("retry"), 3)])


class Api:
    def __init__(self, session, store, labeler):
        self.session = session
        self.store = store
        self.labeler = labeler
        self.nets = []

    def state(self):
        return {"demo": self.session.demo, "root": os.geteuid() == 0, "cfg": self.session.cfg,
                "freqs": [round(f, 4) for f in SPEC_FREQS], "label": self.labeler.status(),
                "can_label": bool(self.labeler.path)}

    def scan(self):
        from webui import ApiError
        if self.session.demo:
            self.nets = [
                {"ssid": "Réseau-démo", "bssid": "02:00:00:00:00:01", "chan": 6, "signal": 78,
                 "band": "2,4 GHz", "secure": True},
                {"ssid": "Réseau-démo-5G", "bssid": "02:00:00:00:00:02", "chan": 36, "signal": 55,
                 "band": "5 GHz", "secure": True},
            ]
        else:
            import control
            try:
                self.nets = control.scan_networks()
            except RuntimeError as e:
                raise ApiError(str(e))
        return self.nets

    def ifaces(self):
        if self.session.demo:
            return [{"name": "wlan-demo", "type": "monitor", "channels": list(range(1, 14)) + [36], "bfi_capable": True}]
        import control
        return control.list_ifaces()

    def start(self, body):
        from webui import ApiError
        sens = body.get("sensitivity", "normal")
        if sens not in SENSITIVITY:
            raise ApiError("unknown sensitivity")
        bssid = str(body.get("bssid", "")).lower()
        net = next((n for n in self.nets if n["bssid"] == bssid), None)
        if net is None:
            raise ApiError("unknown network: scan again")
        if body.get("authorized") is not True:
            # Vérifié aussi côté serveur : une case cochée côté page ne suffit pas, un appel direct à
            # l'API doit être refusé de la même façon (pas de contournement en sautant l'interface).
            raise ApiError(f"confirm you're authorized to listen to \u201c{net['ssid']}\u201d before starting")
        iface = body.get("iface")
        ping = str(body.get("ping") or "").strip()
        if ping:
            import control
            try:
                ping = control.valid_ping_target(ping)
            except ValueError:
                raise ApiError("invalid IP to ping: a local-network IPv4 address is required")
        if not self.session.demo:
            if os.geteuid() != 0:
                raise ApiError("run the script with sudo to listen in monitor mode")
            import control
            known = {i["name"]: i for i in self.ifaces()}
            if iface not in known:
                raise ApiError("unknown interface")
            if net["chan"] not in known[iface]["channels"]:
                raise ApiError(f"this interface does not support channel {net['chan']}")
            if control.is_connected(iface):
                raise ApiError("this interface is used by your own connection: choose another one")
        cfg = {"iface": iface, "bssid": net["bssid"], "ssid": net["ssid"], "chan": net["chan"],
               "ping": ping or None}
        self.session.start(cfg, sens)
        self.store.save(cfg, sens)
        return self.state()

    def stop(self):
        self.session.stop()
        self.store.clear()
        self.labeler.set(None)
        return self.state()

    def label(self, body):
        from webui import ApiError
        name = body.get("label")
        if name is not None and name not in Labeler.NAMES:
            raise ApiError("unknown label")
        if name and not self.labeler.path:
            raise ApiError("labeling unavailable: no state file (--state-file)")
        if name and not self.session.cfg:
            raise ApiError("start listening first")
        self.labeler.set(name)
        return self.state()

    def recalibrate(self):
        from webui import ApiError
        cfg = self.session.cfg
        if not cfg:
            raise ApiError("nothing is running")
        self.session.start(cfg, cfg["sens"])
        return self.state()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("-i", "--iface", help="interface already in monitor mode (console mode)")
    ap.add_argument("--ssid", help="SSID of YOUR AP (BSSID locked on the first beacon seen)")
    ap.add_argument("--bssid", help="BSSID of YOUR AP (takes priority over --ssid)")
    ap.add_argument("--web", type=int, nargs="?", const=8765, metavar="PORT",
                    help="local web interface (127.0.0.1 only), port 8765 by default")
    ap.add_argument("--demo", action="store_true", help="simulated data, no hardware needed")
    ap.add_argument("--calib", type=float, default=30.0,
                    help="duration of the initial learning phase (s); the room does not need to be empty")
    ap.add_argument("--window", type=float, default=5.0, help="sliding window (s)")
    ap.add_argument("--log", help="local CSV output file")
    ap.add_argument("--state-file", help="remembers the last network and resumes it at boot")
    ap.add_argument("--quiet", action="store_true", help="only print state changes")
    args = ap.parse_args()
    headless = bool(args.iface and (args.ssid or args.bssid))
    if args.web is None and not args.demo and not headless:
        ap.error("--iface and (--ssid or --bssid) are required, or use --web")

    session = Session(args.demo, args.calib, args.window)
    store = StateStore(None if args.demo else args.state_file)
    if args.demo:
        label_path = os.path.join(tempfile.mkdtemp(prefix="rssi-demo-"), "sessions.csv")
    else:
        label_path = os.path.join(os.path.dirname(os.path.abspath(args.state_file)), "sessions.csv") \
            if args.state_file else None
    labeler = Labeler(label_path)
    last_try, last_state = float("-inf"), None
    hub = None
    if args.web is not None:
        from webui import Hub, serve
        hub = Hub()
        serve(hub, args.web, Api(session, store, labeler), secrets.token_urlsafe(24))
        print(f"Interface: http://127.0.0.1:{args.web}/", flush=True)
        if not args.demo and os.geteuid() != 0:
            print("Warning: without sudo, listening in monitor mode will be refused.", flush=True)
    if headless:
        session.start({"iface": args.iface, "bssid": args.bssid, "ssid": args.ssid})
    elif args.demo and args.web is None:
        session.start({"iface": "demo"})

    log_f = log_w = None
    if args.log:
        log_f = open(args.log, "a", newline="")
        log_w = csv.writer(log_f)
        if log_f.tell() == 0:
            log_w.writerow(["ts", "n", "fps", "retry_pct", "mean_dbm", "std_db", "cusum_pct", "state"])
    try:
        while True:
            time.sleep(1)
            det, cfg, bfi = session.det, session.cfg, session.bfi
            ts = time.strftime("%H:%M:%S")
            if cfg and not args.demo and not os.path.exists(f"/sys/class/net/{cfg['iface']}"):
                print(f"{ts} | interface {cfg['iface']} is gone, listening stopped", flush=True)
                session.stop()
                det = cfg = None
            if det is None:
                wanted = store.load()
                if wanted and time.monotonic() - last_try > 60 and os.geteuid() == 0:
                    last_try = time.monotonic()
                    try:
                        if resume(session, wanted):
                            print(f"{ts} | resumed listening on {wanted['cfg']['iface']}", flush=True)
                    except Exception as e:
                        print(f"{ts} | could not resume: {e}", flush=True)
                    det, cfg, bfi = session.det, session.cfg, session.bfi
            if det is None:
                if hub:
                    hub.publish({"state": "IDLE", "n": 0, "mean": None, "std": None, "ts": ts,
                                 "on_thr": None, "demo": args.demo, "cfg": None, "label": None, "bfi": None})
                continue
            r = det.evaluate(time.monotonic())
            if r["state"] == "NO-DATA":
                line = f"{ts} | n={r['n']:3d} | not enough frames (wrong channel? AP too far?)"
            elif r["state"] == "CALIB":
                line = f"{ts} | LEARNING {r['progress']:.0f}/{args.calib:.0f}s | std {r['std']:.2f}"
            else:
                retry = "–" if r["retry"] is None else f"{100 * r['retry']:.0f}%"
                line = (f"{ts} | {r['fps']:4.1f} fr/s | retries {retry} | {r['mean']:.1f} dBm | "
                        f"std {r['std']:.2f} | CUSUM {100 * r['cusum']:3.0f}% | {r['state']}")
            if not args.quiet or r["state"] != last_state:
                print(line, flush=True)
            last_state = r["state"]
            labeler.record(r)
            if hub:
                hub.publish({**r, "ts": ts, "on_thr": det.on_thr, "demo": args.demo, "cfg": cfg,
                             "label": labeler.status(), "bfi": bfi.stats() if bfi else None})
            if log_w and r["mean"] is not None:
                retry_pct = "" if r["retry"] is None else f"{100 * r['retry']:.1f}"
                cusum_pct = "" if r["cusum"] is None else f"{100 * r['cusum']:.0f}"
                log_w.writerow([ts, r["n"], f"{r['fps']:.1f}", retry_pct, f"{r['mean']:.2f}",
                                f"{r['std']:.3f}", cusum_pct, r["state"]])
                log_f.flush()
    except KeyboardInterrupt:
        pass
    finally:
        session.stop()
        if log_f:
            log_f.close()


if __name__ == "__main__":
    sys.exit(main())
