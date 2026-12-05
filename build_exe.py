#!/usr/bin/env python3
"""
Builds "KB884L Control.exe": one file, no Python needed on the target PC.

    python -m pip install pyinstaller      (once)
    python build_exe.py

Output: dist\\KB884L Control.exe
Also (re)draws kb884l.ico (app icon) with the standard library only.
"""
import colorsys
import os
import struct
import subprocess
import sys
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
ICO = os.path.join(HERE, "kb884l.ico")


def _png(size, px):
    """px: list of rows of (r,g,b,a) -> PNG bytes."""
    raw = b"".join(b"\0" + bytes(c for p in row for c in p) for row in px)

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def _inside_round_rect(x, y, x0, y0, x1, y1, r):
    if x < x0 or x > x1 or y < y0 or y > y1:
        return False
    cx = min(max(x, x0 + r), x1 - r)
    cy = min(max(y, y0 + r), y1 - r)
    return (x - cx) ** 2 + (y - cy) ** 2 <= r * r


def draw(size):
    """Keyboard with rainbow keys and a little screen, drawn 4x supersampled."""
    ss = 4
    n = size * ss
    s = n / 256.0
    body = (int(18 * s), int(58 * s), int(238 * s), int(206 * s), int(26 * s))
    screen = (int(176 * s), int(70 * s), int(226 * s), int(100 * s), int(6 * s))
    keys = []
    rows, cols = 4, 9
    kx0, ky0, kx1, ky1 = 32 * s, 110 * s, 224 * s, 194 * s
    kw, kh = (kx1 - kx0) / cols, (ky1 - ky0) / rows
    for r in range(rows):
        for c in range(cols):
            if r == rows - 1 and 2 < c < 7:
                if c != 3:
                    continue
                x0, x1 = kx0 + 3 * kw, kx0 + 7 * kw
            else:
                x0, x1 = kx0 + c * kw, kx0 + (c + 1) * kw
            y0 = ky0 + r * kh
            hue = (c / cols + r * 0.04) % 1.0
            col = tuple(int(v * 255) for v in colorsys.hsv_to_rgb(hue, 0.85, 1.0))
            keys.append((x0 + 3 * s, y0 + 3 * s, x1 - 3 * s, y0 + kh - 3 * s, 4 * s, col))
    big = [[(0, 0, 0, 0)] * n for _ in range(n)]
    for y in range(n):
        for x in range(n):
            if _inside_round_rect(x, y, *body):
                p = (36, 40, 50, 255)
                if _inside_round_rect(x, y, *screen):
                    p = (90, 200, 255, 255)
                elif y < 104 * s and 30 * s < x < 160 * s and 74 * s < y < 92 * s:
                    p = (60, 66, 80, 255)  # top bar
                for (a, b, c, d, r, col) in keys:
                    if _inside_round_rect(x, y, a, b, c, d, r):
                        p = col + (255,)
                        break
                big[y][x] = p
    px = []
    for y in range(size):
        row = []
        for x in range(size):
            acc = [0, 0, 0, 0]
            for dy in range(ss):
                for dx in range(ss):
                    p = big[y * ss + dy][x * ss + dx]
                    a = p[3]
                    acc[0] += p[0] * a
                    acc[1] += p[1] * a
                    acc[2] += p[2] * a
                    acc[3] += a
            a = acc[3]
            row.append((acc[0] // a, acc[1] // a, acc[2] // a, a // (ss * ss)) if a else (0, 0, 0, 0))
        px.append(row)
    return _png(size, px)


def make_icon():
    sizes = [16, 24, 32, 48, 64, 128, 256]
    pngs = [draw(sz) for sz in sizes]
    head = struct.pack("<HHH", 0, 1, len(sizes))
    off = 6 + 16 * len(sizes)
    entries = b""
    for sz, data in zip(sizes, pngs):
        entries += struct.pack("<BBBBHHII", sz % 256, sz % 256, 0, 0, 1, 32, len(data), off)
        off += len(data)
    with open(ICO, "wb") as f:
        f.write(head + entries + b"".join(pngs))
    print("icon:", ICO)


def build():
    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile",
           "--windowed", "--name", "KB884L Control", "--icon", ICO,
           "--add-data", "%s%s." % (ICO, os.pathsep),
           "--distpath", os.path.join(HERE, "dist"), "--workpath", os.path.join(HERE, "build"),
           "--specpath", os.path.join(HERE, "build"),
           os.path.join(HERE, "kb884l_control.py")]
    subprocess.check_call(cmd)
    print("\nDone:", os.path.join(HERE, "dist", "KB884L Control.exe"))


if __name__ == "__main__":
    make_icon()
    if "--icon-only" not in sys.argv:
        build()
