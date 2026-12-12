#!/usr/bin/env python3
"""Rapport sur les sessions étiquetées (boutons « Pièce vide » / « Je bouge » de l'interface).

Usage : sudo python3 /opt/rssi-presence/label_report.py [/var/lib/rssi-presence/sessions.csv]
"""
import csv
import statistics
import sys

GAP = 5.0
USABLE = ("EMPTY", "PRESENT")
TARGET_PER_HOUR = {"low": 1 / 24, "normal": 1.0, "high": 6.0}


def load(path):
    rows = []
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            try:
                rows.append({"ts": float(r["ts_epoch"]), "label": r["label"], "state": r["state"]})
            except (KeyError, ValueError):
                continue
    rows.sort(key=lambda r: r["ts"])
    return rows


def segments(rows):
    segs, cur = [], []
    for r in rows:
        if cur and (r["label"] != cur[-1]["label"] or r["ts"] - cur[-1]["ts"] > GAP):
            segs.append(cur)
            cur = []
        cur.append(r)
    if cur:
        segs.append(cur)
    return segs


def analyze(rows):
    quiet = {"secs": 0.0, "alarms": 0}
    moving = {"segments": 0, "detected": 0, "delays": [], "present_secs": 0.0, "secs_after": 0.0}
    for seg in segments(rows):
        usable = [r for r in seg if r["state"] in USABLE]
        if not usable:
            continue
        secs = usable[-1]["ts"] - usable[0]["ts"] + 1
        if seg[0]["label"] == "vide":
            quiet["secs"] += secs
            prev = "EMPTY"
            for r in usable:
                if r["state"] == "PRESENT" and prev != "PRESENT":
                    quiet["alarms"] += 1
                prev = r["state"]
        elif seg[0]["label"] == "mouvement":
            moving["segments"] += 1
            first = next((r for r in usable if r["state"] == "PRESENT"), None)
            if first is None:
                continue
            moving["detected"] += 1
            moving["delays"].append(first["ts"] - seg[0]["ts"])
            after = [r for r in usable if r["ts"] >= first["ts"]]
            moving["secs_after"] += len(after)
            moving["present_secs"] += sum(1 for r in after if r["state"] == "PRESENT")
    return {"quiet": quiet, "moving": moving}


def render(res):
    q, m = res["quiet"], res["moving"]
    out = []
    if q["secs"]:
        hours = q["secs"] / 3600
        out.append(f"Pièce vide : {q['secs'] / 60:.0f} min enregistrées, {q['alarms']} fausse(s) alerte(s).")
        if q["alarms"] == 0:
            out.append(f"  Aucune fausse alerte : borne haute à 95 % ≈ {3 / hours:.1f} par heure (règle de trois).")
        else:
            out.append(f"  Taux observé ≈ {q['alarms'] / hours:.1f} par heure.")
        if hours < 1:
            out.append("  Moins d'une heure de données : l'estimation reste très incertaine.")
        out.append(f"  Cibles : Basse {TARGET_PER_HOUR['low']:.2f}/h, Normale {TARGET_PER_HOUR['normal']:.0f}/h, "
                   f"Haute {TARGET_PER_HOUR['high']:.0f}/h.")
    else:
        out.append("Pièce vide : aucune donnée utilisable.")
    if m["segments"]:
        out.append(f"Mouvement : {m['detected']}/{m['segments']} épisode(s) détecté(s).")
        if m["delays"]:
            out.append(f"  Délai de détection médian : {statistics.median(m['delays']):.0f} s "
                       f"(min {min(m['delays']):.0f}, max {max(m['delays']):.0f}).")
            out.append(f"  Après la 1re détection, signalé « mouvement » {100 * m['present_secs'] / m['secs_after']:.0f} % du temps.")
        if m["detected"] < m["segments"]:
            out.append("  Des épisodes n'ont pas été détectés : essaie la sensibilité Haute, ou ajoute du trafic généré.")
    else:
        out.append("Mouvement : aucune donnée utilisable.")
    return "\n".join(out)


if __name__ == "__main__":
    path = sys.argv[1] if len(sys.argv) > 1 else "/var/lib/rssi-presence/sessions.csv"
    try:
        print(render(analyze(load(path))))
    except FileNotFoundError:
        sys.exit(f"Aucun fichier {path} : utilise d'abord les boutons d'étiquetage.")
