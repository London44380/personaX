# PersonaX

Detects presence and motion in a room from Wi-Fi signal fluctuations of your own access point — no camera, no wearable — and, on compatible 5 GHz hardware, additionally observes beamforming feedback (BFI) frames as a richer, still experimental signal.

**Use only on your own Wi-Fi network, or with the explicit consent of its owner.** The web UI requires you to confirm this for every network you select, and the tool only ever looks at traffic to/from the one access point you picked.

![Demo: console `--demo` mode (simulated signal, no hardware needed)](docs/demo.gif)

## What it does

- **RSSI motion detection**: puts a Wi-Fi adapter in monitor mode and watches the signal strength (RSSI) of frames from your own access point. A CUSUM change detector on the log-variance flags motion, with a threshold set from a target mean time between false alarms (Siegmund's ARL0), so sensitivity is expressed in "false alarms per hour/day" rather than an arbitrary number.
- **Slow-peak view**: a Lomb-Scargle periodogram over the last 60 seconds of signal, to flag an isolated low-frequency component (0.1–0.6 Hz) that may indicate breathing when the room is otherwise quiet. Indicative only — never treated as a measurement.
- **Beamforming Feedback (BFI) observation** *(new, experimental)*: on the same capture, counts VHT/HE action frames your Wi-Fi 5/6 devices send to the access point (a richer per-subcarrier channel measurement than plain RSSI). Only counted and displayed — **no pose, silhouette or position is derived from it**. Requires a 5 GHz, VHT/HE-capable adapter; on 2.4 GHz-only hardware the rate simply stays at 0.
- **Local web UI** (127.0.0.1 only, token-protected): pick the interface and your network from a live scan, start/stop listening, tune sensitivity, label ground truth ("empty room" / "I'm moving") for later validation, and watch live RSSI/CUSUM/spectrogram/BFI stats over Server-Sent Events.
- **Headless CLI mode** for scripted use, with CSV logging and state persistence (resumes the last network after a reboot).
- **Demo mode** with simulated data — no Wi-Fi hardware required to try it out.

## Requirements

- Linux with systemd
- Python 3.9+
- [scapy](https://scapy.net/) (`pip install scapy`, or `pip install --user scapy`)
- `iw` and NetworkManager (`nmcli`)
- A Wi-Fi adapter that supports monitor mode (BFI observation additionally needs 5 GHz + VHT/HE support)
- Root (sudo) to install the service and switch the adapter to monitor mode

## Usage

Install as a systemd service (copies the tool to `/opt/rssi-presence`, since a user's home directory may be encrypted/remounted after boot):

```sh
sudo ./install-service.sh install
# then open http://127.0.0.1:8765/
```

Uninstall:

```sh
sudo ./install-service.sh uninstall
```

Headless, console-only:

```sh
sudo python3 rssi_presence.py -i wlan0mon --ssid "YourNetwork" --log readings.csv
```

Try it without any hardware:

```sh
python3 rssi_presence.py --demo --web
```

If your adapter doesn't expose a monitor-mode interface after being plugged in (some rtl8xxxu dongles need a driver re-bind), `setup-monitor.sh` can bring it up by hand:

```sh
sudo ./setup-monitor.sh up wlan0 "YourNetwork"
sudo ./setup-monitor.sh down wlan0
```

## Options

```
usage: rssi_presence.py [-h] [-i IFACE] [--ssid SSID] [--bssid BSSID]
                        [--web [PORT]] [--demo] [--calib CALIB]
                        [--window WINDOW] [--log LOG]
                        [--state-file STATE_FILE] [--quiet]

Wi-Fi RSSI motion detector (monitor mode), on YOUR OWN access point.
Detection: CUSUM on the log-variance of 1 s blocks, threshold set by a target
mean time between false alarms (ARL0). Spectral view: Lomb-Scargle periodogram
over the last 60 seconds.

options:
  -h, --help            show this help message and exit
  -i IFACE, --iface IFACE
                        interface already in monitor mode (console mode)
  --ssid SSID           SSID of YOUR AP (BSSID locked on the first beacon
                        seen)
  --bssid BSSID         BSSID of YOUR AP (takes priority over --ssid)
  --web [PORT]          local web interface (127.0.0.1 only), port 8765 by
                        default
  --demo                simulated data, no hardware needed
  --calib CALIB         duration of the initial learning phase (s); the room
                        does not need to be empty
  --window WINDOW       sliding window (s)
  --log LOG             local CSV output file
  --state-file STATE_FILE
                        remembers the last network and resumes it at boot
  --quiet               only print state changes
```

## Notes

- A single RSSI sensor gives you presence/motion, not a position in the room — there is no triangulation and no camera-like output.
- BFI observation is a first step toward richer Wi-Fi sensing, not a replacement for it: turning raw BFI counts into pose or room-position estimates would need dedicated hardware (e.g. several CSI-capable nodes) and a trained model, which this tool does not attempt.
- The web UI's authorization checkbox is enforced again, independently, on the server side — an API call that skips the web page is refused the same way.
- `test_rssi_presence.py` covers the detector, the labeler, the math (Lomb-Scargle, Siegmund threshold) and the parsing helpers; run with `python3 -m unittest test_rssi_presence`.
- `label_report.py` turns a labeled session into false-alarm-rate and detection-delay numbers: `sudo python3 /opt/rssi-presence/label_report.py`.

## License

All rights reserved. © 2026 London088. Source is published for review and transparency; no license to use, copy, modify or redistribute is granted.
