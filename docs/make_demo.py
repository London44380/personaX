#!/usr/bin/env python3
"""Generate docs/demo.gif: a fake terminal drawn with Pillow from REAL PersonaX
output recorded in docs/demo_console.ansi (no screen capture, no metadata in
the GIF). --demo is simulated data, no Wi-Fi hardware or real network involved.
Lines are colored by state (LEARNING/EMPTY/PRESENT) using the same palette as
the tool's own web UI (index.html --warn/--ok/--bad), not fabricated content.

Re-record the output:
    cd docs
    timeout 20 python3 ../rssi_presence.py --demo --calib 3 > demo_console.ansi 2>&1

Usage: python3 docs/make_demo.py   (needs Pillow)
"""
import re
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
FONT = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf", 13)
CW, CH = 8, 17
COLS, ROWS = 92, 20
W, H = COLS * CW + 20, ROWS * CH + 44
BG, FG, BAR = (11, 14, 20), (215, 220, 230), (18, 23, 34)   # index.html --bg/--txt/--panel
ACC = (91, 157, 255)    # --acc
OK = (47, 191, 113)     # --ok   (EMPTY)
BAD = (255, 84, 104)    # --bad  (PRESENT)
WARN = (229, 169, 61)   # --warn (LEARNING)
DIM = (125, 135, 156)   # --dim


def color_for(line: str):
    if "LEARNING" in line:
        return WARN
    if line.endswith("PRESENT"):
        return BAD
    if line.endswith("EMPTY"):
        return OK
    return FG


def parse(text):
    return [[(ch, color_for(ln)) for ch in ln] for ln in text.splitlines()]


def render(lines, cursor=True):
    im = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(im)
    d.rectangle([0, 0, W, 24], fill=BAR)
    for i, c in enumerate([(200, 70, 60), (210, 180, 60), (91, 157, 255)]):
        d.ellipse([10 + i * 18, 7, 20 + i * 18, 17], fill=c)
    d.text((W // 2 - 60, 5), "PersonaX - demo", font=FONT, fill=(150, 170, 200))
    lines = lines[-ROWS:]
    for y, line in enumerate(lines):
        for x, (ch, col) in enumerate(line[:COLS]):
            d.text((10 + x * CW, 32 + y * CH), ch, font=FONT, fill=col)
    if cursor and lines:
        x0 = 10 + min(len(lines[-1]), COLS) * CW
        y0 = 32 + (len(lines) - 1) * CH
        d.rectangle([x0, y0, x0 + CW - 2, y0 + CH - 3], fill=ACC)
    return im


frames, durs = [], []


def add(lines, ms, cursor=True):
    frames.append(render(lines, cursor))
    durs.append(ms)


def typed(lines, text, ms=45):
    for i in range(1, len(text) + 1):
        add(lines[:-1] + [lines[-1] + [(c, (150, 165, 190)) for c in text[:i]]], ms)
    lines[-1] = lines[-1] + [(c, (150, 165, 190)) for c in text]


screen = [[(c, DIM) for c in "$ "]]
add(screen, 500)
typed(screen, "rssi_presence.py --demo --calib 3")
add(screen, 500, False)

out = parse((HERE / "demo_console.ansi").read_text())
for i, ln in enumerate(out):
    screen.append(ln)
    add(screen, 420 if "LEARNING" in "".join(c for c, _ in ln) else 260, False)
add(screen, 1200, False)

screen += [[], [(c, DIM) for c in "# --demo: simulated signal, no Wi-Fi hardware or real network involved"]]
add(screen, 3200, False)

frames[0].save(HERE / "demo.gif", save_all=True, append_images=frames[1:], duration=durs,
               loop=0, optimize=True)
print(f"{len(frames)} frames -> docs/demo.gif")
