import math
import random
import unittest
from pathlib import Path
from unittest.mock import patch

from label_report import analyze, render
from control import (disable_usb_autosuspend, parse_channels, parse_iw_dev, parse_scan,
                      restore_managed, set_monitor, valid_ping_target)
import json, os, stat, tempfile
from rssi_presence import (Labeler, KIND_DATA, KIND_OTHER, KIND_RETRY, SPEC_FREQS, PresenceDetector, StateStore,
                           cusum_threshold, frame_kind, lomb_scargle)


def run(det, seconds, sigma, start, rng, rate=10, level=-50):
    """Alimente le détecteur avec du RSSI entier bruité, évalue chaque seconde."""
    states = []
    for s in range(seconds):
        for i in range(rate):
            t = start + s + i / rate
            det.feed(t, round(level + rng.gauss(0, sigma)))
        states.append(det.evaluate(start + s + 1)["state"])
    return states, start + seconds


def det0(**kw):
    return PresenceDetector(spec_every=None, **kw)


class MathTest(unittest.TestCase):
    def test_siegmund_matches_monte_carlo(self):
        rng = random.Random(1)
        for k, arl in ((1.0, 200), (0.75, 150)):
            h = cusum_threshold(k, arl)
            runs = []
            for _ in range(300):
                s = n = 0
                while True:
                    n += 1
                    s = max(0.0, s + rng.gauss(0, 1) - k)
                    if s > h:
                        break
                runs.append(n)
            self.assertAlmostEqual(sum(runs) / len(runs) / arl, 1.0, delta=0.2)

    def test_threshold_grows_with_arl(self):
        self.assertLess(cusum_threshold(1.0, 600), cusum_threshold(1.0, 3600))
        self.assertLess(cusum_threshold(1.0, 3600), cusum_threshold(1.0, 86400))

    def test_lomb_scargle_finds_sinusoid_on_irregular_times(self):
        rng = random.Random(5)
        ts, t = [], 0.0
        while t < 60:
            t += rng.uniform(0.01, 0.12)
            ts.append(t)
        ys = [math.sin(2 * math.pi * 0.3 * t) + rng.gauss(0, 0.7) for t in ts]
        power = lomb_scargle(ts, ys, SPEC_FREQS)
        best = max(range(len(power)), key=power.__getitem__)
        self.assertAlmostEqual(SPEC_FREQS[best], 0.3, delta=0.02)
        self.assertGreater(power[best], 15)

    def test_lomb_scargle_noise_is_normalised(self):
        rng = random.Random(6)
        ts = [i * 0.1 for i in range(600)]
        means = []
        for _ in range(4):
            power = lomb_scargle(ts, [rng.gauss(0, 1) for _ in ts], SPEC_FREQS)
            means.append(sum(power) / len(power))
        self.assertAlmostEqual(sum(means) / len(means), 1.0, delta=0.25)


class DetectorTest(unittest.TestCase):
    def test_empty_then_motion_then_empty(self):
        rng = random.Random(1)
        det = det0()
        st, t = run(det, 40, 0.5, 0, rng)
        self.assertEqual(st[-1], "EMPTY")
        st, t = run(det, 15, 3.0, t, rng)
        self.assertIn("PRESENT", st)
        self.assertEqual(st[-1], "PRESENT")
        st, t = run(det, 40, 0.5, t, rng)
        self.assertEqual(st[-1], "EMPTY")

    def test_learns_without_an_empty_room(self):
        rng = random.Random(4)
        det = det0()
        t, cycles = 0, []
        for _ in range(12):
            moving, t = run(det, 20, 3.0, t, rng)
            quiet, t = run(det, 40, 0.5, t, rng)
            cycles.append((moving, quiet))
        for moving, quiet in cycles[-3:]:
            self.assertEqual(moving[-8:], ["PRESENT"] * 8)
            self.assertEqual(quiet[-8:], ["EMPTY"] * 8)

    def test_perfectly_stable_baseline_still_detects(self):
        rng = random.Random(2)
        det = det0()
        st, t = run(det, 40, 0.0, 0, rng)
        self.assertEqual(st[-1], "EMPTY")
        st, t = run(det, 10, 2.5, t, rng)
        self.assertEqual(st[-1], "PRESENT")

    def test_false_alarm_rate_near_target(self):
        total, hours = 0, 0
        for sigma in (0.3, 0.6, 1.0):
            rng = random.Random(7)
            det = det0(arl0=3600.0)
            st, _ = run(det, 3 * 3600, sigma, 0, rng)
            total += sum(1 for a, b in zip(["EMPTY"] + st, st) if b == "PRESENT" and a != "PRESENT")
            hours += 3
        self.assertLessEqual(total, 2.5 * hours)

    def test_score_resets_after_release(self):
        rng = random.Random(8)
        det = det0()
        _, t = run(det, 40, 0.5, 0, rng)
        _, t = run(det, 15, 3.0, t, rng)
        run(det, 40, 0.5, t, rng)
        self.assertLess(det.S, det.h / 2)

    def test_spectrum_flags_slow_peak_only_when_empty(self):
        rng = random.Random(9)
        det = PresenceDetector(calib_secs=20)
        out = None
        for s in range(90):
            for i in range(20):
                t = s + i / 20
                det.feed(t, round(-50 + 0.9 * math.sin(2 * math.pi * 0.27 * t) + rng.gauss(0, 0.5)))
            out = det.evaluate(s + 1)
        self.assertEqual(out["state"], "EMPTY")
        self.assertIsNotNone(out["resp"])
        self.assertAlmostEqual(out["resp"]["hz"], 0.27, delta=0.03)
        self.assertEqual(len(out["spec"]), len(SPEC_FREQS))

    def test_no_slow_peak_in_white_noise(self):
        rng = random.Random(10)
        det = PresenceDetector(calib_secs=20)
        flagged = 0
        for s in range(150):
            for i in range(20):
                det.feed(s + i / 20, round(-50 + rng.gauss(0, 0.8)))
            r = det.evaluate(s + 1)
            flagged += r["resp"] is not None
        self.assertLessEqual(flagged, 5)

    def test_not_enough_samples(self):
        det = det0()
        det.feed(0.0, -50)
        self.assertEqual(det.evaluate(1.0)["state"], "NO-DATA")


class ParseTest(unittest.TestCase):
    def test_scan_escaped_colons_and_sort(self):
        text = ("Box\\:Wifi:AA\\:BB\\:CC\\:DD\\:EE\\:01:6:40:WPA2\n"
                ":AA\\:BB\\:CC\\:DD\\:EE\\:02:1:90:WPA2\n"
                "Autre:AA\\:BB\\:CC\\:DD\\:EE\\:03:36:72:--\n")
        nets = parse_scan(text)
        self.assertEqual([n["ssid"] for n in nets], ["Autre", "Box:Wifi"])
        self.assertEqual(nets[1]["bssid"], "aa:bb:cc:dd:ee:01")
        self.assertEqual(nets[0]["band"], "5 GHz")
        self.assertFalse(nets[0]["secure"])

    def test_iw_dev_and_channels(self):
        out = "phy#0\n\tInterface wlp2s0\n\t\ttype managed\nphy#1\n\tInterface wlx1\n\t\ttype monitor\n"
        ifs = parse_iw_dev(out)
        self.assertEqual([(i["name"], i["phy"], i["type"]) for i in ifs],
                         [("wlp2s0", "phy0", "managed"), ("wlx1", "phy1", "monitor")])
        info = "\t\t\t* 2412.0 MHz [1] (20.0 dBm)\n\t\t\t* 2467.0 MHz [12] (disabled)\n\t\t\t* 5180.0 MHz [36] (22.0 dBm)\n"
        self.assertEqual(parse_channels(info), [1, 36])


class UsbAutosuspendTest(unittest.TestCase):
    def _fake_net(self, tmp):
        tmp = Path(tmp)
        usbdev = tmp / "usb" / "3-3.1"
        (usbdev / "power").mkdir(parents=True)
        (usbdev / "power" / "control").write_text("auto")
        (usbdev / "3-3.1:1.0").mkdir()
        net = tmp / "net"
        (net / "wlx1").mkdir(parents=True)
        (net / "wlx1" / "device").symlink_to(usbdev / "3-3.1:1.0")
        return net, usbdev / "power" / "control"

    def test_writes_on_for_usb_iface(self):
        with tempfile.TemporaryDirectory() as tmp:
            net, ctrl = self._fake_net(tmp)
            disable_usb_autosuspend("wlx1", net_base=net)
            self.assertEqual(ctrl.read_text(), "on")

    def test_silent_noop_for_missing_or_non_usb_iface(self):
        with tempfile.TemporaryDirectory() as tmp:
            net = Path(tmp) / "net"
            net.mkdir()
            disable_usb_autosuspend("wlp2s0", net_base=net)  # no such interface : no crash

    @staticmethod
    def _ok(calls):
        def run(cmd, timeout=20):
            calls.append(tuple(cmd))
            return type("R", (), {"returncode": 0, "stderr": ""})()
        return run

    def test_set_monitor_disables_autosuspend_before_switching_modes(self):
        calls = []
        with patch("control.disable_usb_autosuspend", lambda iface: calls.append("nosleep")), \
             patch("control._run", self._ok(calls)):
            set_monitor("wlx1", 6)
        self.assertEqual(calls[0], "nosleep")

    def test_restore_managed_brings_interface_back_up(self):
        calls = []
        with patch("control._run", self._ok(calls)):
            restore_managed("wlx1")
        self.assertEqual(calls[-1], ("ip", "link", "set", "wlx1", "up"))


class StateTest(unittest.TestCase):
    CFG = {"iface": "wlx1", "bssid": "aa:bb:cc:dd:ee:01", "ssid": "Box", "chan": 6, "extra": "ignoré"}

    def test_roundtrip_perms_and_clear(self):
        with tempfile.TemporaryDirectory() as d:
            st = StateStore(os.path.join(d, "state.json"))
            self.assertIsNone(st.load())
            st.save(self.CFG, "high")
            got = st.load()
            self.assertEqual(got["sens"], "high")
            self.assertNotIn("extra", got["cfg"])
            self.assertEqual(stat.S_IMODE(os.stat(st.path).st_mode), 0o600)
            st.clear()
            self.assertIsNone(st.load())
            st.clear()

    def test_corrupt_or_invalid_state_is_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.json")
            st = StateStore(p)
            for bad in ("pas du json", json.dumps({"cfg": {"iface": "x"}}),
                        json.dumps({"cfg": {"iface": "x", "bssid": "b", "ssid": "s", "chan": 1}, "sens": "evil"})):
                with open(p, "w") as f:
                    f.write(bad)
                self.assertIsNone(st.load())

    def test_disabled_store(self):
        st = StateStore(None)
        st.save(self.CFG, "normal")
        self.assertIsNone(st.load())


class TrafficTest(unittest.TestCase):
    def test_frame_kind(self):
        self.assertEqual(frame_kind(0, 0x08), KIND_OTHER)
        self.assertEqual(frame_kind(2, 0x00), KIND_DATA)
        self.assertEqual(frame_kind(2, 0x08), KIND_RETRY)
        self.assertEqual(frame_kind(2, 0x02 | 0x08), KIND_RETRY)

    def test_retry_rate_and_fps(self):
        det = PresenceDetector()
        for i in range(40):
            det.feed(i / 10, -50, KIND_RETRY if i % 4 == 0 else KIND_DATA)
        for i in range(10):
            det.feed(4 + i / 10, -50, KIND_OTHER)
        r = det.evaluate(4.5)
        self.assertAlmostEqual(r["retry"], 0.25)
        self.assertAlmostEqual(r["fps"], 10.0)

    def test_retry_unknown_with_few_data_frames(self):
        det = PresenceDetector()
        for i in range(30):
            det.feed(i / 10, -50, KIND_OTHER)
        for i in range(3):
            det.feed(3.0, -50, KIND_RETRY)
        self.assertIsNone(det.evaluate(3.1)["retry"])

    def test_ping_target_validation(self):
        self.assertEqual(valid_ping_target(" 192.168.1.20 "), "192.168.1.20")
        self.assertEqual(valid_ping_target("10.0.0.5"), "10.0.0.5")
        for bad in ("8.8.8.8", "127.0.0.1", "169.254.1.1", "224.0.0.1", "0.0.0.0",
                    "::1", "fe80::1", "-f", "192.168.1.1; id", "", "exemple.fr", "100.64.0.1"):
            with self.assertRaises(ValueError):
                valid_ping_target(bad)

    def test_state_keeps_valid_ping_and_rejects_public_one(self):
        with tempfile.TemporaryDirectory() as d:
            st = StateStore(os.path.join(d, "s.json"))
            cfg = {"iface": "w", "bssid": "aa", "ssid": "s", "chan": 6, "ping": "192.168.1.20"}
            st.save(cfg, "normal")
            self.assertEqual(st.load()["cfg"]["ping"], "192.168.1.20")
            st.save({**cfg, "ping": "8.8.8.8"}, "normal")
            self.assertIsNone(st.load())


class LabelTest(unittest.TestCase):
    @staticmethod
    def rows(label, start, states):
        return [{"ts": start + i, "label": label, "state": st} for i, st in enumerate(states)]

    def test_quiet_false_alarms_counted_as_onsets(self):
        st = ["EMPTY"] * 50 + ["PRESENT"] * 5 + ["EMPTY"] * 40 + ["PRESENT"] * 3 + ["EMPTY"] * 20
        res = analyze(self.rows("vide", 1000, st))
        self.assertEqual(res["quiet"]["alarms"], 2)
        self.assertEqual(res["quiet"]["secs"], len(st))

    def test_moving_delay_miss_and_gap_split(self):
        a = self.rows("mouvement", 0, ["EMPTY"] * 4 + ["PRESENT"] * 10 + ["EMPTY"] * 2)
        b = self.rows("mouvement", 100, ["EMPTY"] * 20)
        res = analyze(a + b)
        m = res["moving"]
        self.assertEqual((m["segments"], m["detected"]), (2, 1))
        self.assertEqual(m["delays"], [4])
        self.assertAlmostEqual(m["present_secs"] / m["secs_after"], 10 / 12)

    def test_calibration_rows_are_ignored_and_render_runs(self):
        rows = self.rows("vide", 0, ["CALIB"] * 30 + ["EMPTY"] * 60)
        res = analyze(rows)
        self.assertEqual(res["quiet"]["secs"], 60)
        text = render(res)
        self.assertIn("Aucune fausse alerte", text)
        self.assertIn("Mouvement : aucune donnée", text)

    def test_labeler_writes_only_while_active_and_caps(self):
        with tempfile.TemporaryDirectory() as d:
            lab = Labeler(os.path.join(d, "s.csv"))
            r = {"state": "EMPTY", "cusum": 0.1, "std": 0.5, "mean": -50.0, "fps": 10.0, "retry": None}
            lab.record(r)
            self.assertFalse(os.path.exists(lab.path))
            lab.set("vide")
            lab.record(r)
            lab.record(r)
            with open(lab.path) as f:
                lines = f.read().splitlines()
            self.assertEqual(len(lines), 3)
            self.assertEqual(stat.S_IMODE(os.stat(lab.path).st_mode), 0o600)
            self.assertEqual(lab.status()["name"], "vide")
            lab.since -= Labeler.MAX_SECS + 5
            lab.record(r)
            self.assertIsNone(lab.status())
            with open(lab.path) as f:
                self.assertEqual(len(f.read().splitlines()), 3)


if __name__ == "__main__":
    unittest.main()
