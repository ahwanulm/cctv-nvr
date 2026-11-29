#!/usr/bin/env python3
"""Draw the panel's app icons as PNG with the standard library only.

The box has no image library (no PIL, no cv2), so the shapes are rendered
here directly with 4x4 supersampling and written with zlib:

    python3 tools/make_icons.py app/

writes icon-192.png, icon-512.png (rounded tile) and icon-maskable-512.png
(full-bleed, content inside the 80 % safe zone Android crops to).
"""
import math
import os
import struct
import sys
import zlib

BG = (17, 19, 22)          # --inv-bg / dark panel
BODY = (232, 234, 237)     # camera dome
LENS = (17, 19, 22)
ACCENT = (245, 158, 11)    # --accent


def png(path, w, h, rows):
    raw = b"".join(b"\x00" + bytes(r) for r in rows)

    def chunk(t, d):
        c = struct.pack(">I", len(d)) + t + d
        return c + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    data = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))
    with open(path, "wb") as fh:
        fh.write(data)


def shade(x, y, s, maskable):
    """RGBA of one sample at (x, y) in a 0..1 square."""
    # tile: rounded square (normal) or full bleed (maskable)
    if not maskable:
        r = 0.22
        cx, cy = min(max(x, r), 1 - r), min(max(y, r), 1 - r)
        if (x - cx) ** 2 + (y - cy) ** 2 > r * r:
            return None
    k = 0.8 if maskable else 1.0                      # shrink into the safe zone
    u, v = (x - 0.5) / k + 0.5, (y - 0.5) / k + 0.5
    # dome: a circle on a short base, like the H6C
    d = math.hypot(u - 0.5, v - 0.47)
    base = 0.30 <= u <= 0.70 and 0.66 <= v <= 0.76
    foot = 0.24 <= u <= 0.76 and 0.74 <= v <= 0.80
    if d <= 0.075:
        return ACCENT if d <= 0.045 else LENS          # lens with amber eye
    if d <= 0.27 or base or foot:
        if 0.13 <= d <= 0.165:
            return LENS                                 # lens ring
        return BODY
    return BG


def render(n, maskable):
    ss = 4
    rows = []
    for py in range(n):
        row = []
        for px in range(n):
            acc = [0, 0, 0, 0]
            for sy in range(ss):
                for sx in range(ss):
                    c = shade((px + (sx + 0.5) / ss) / n, (py + (sy + 0.5) / ss) / n, n, maskable)
                    if c is not None:
                        acc[0] += c[0]; acc[1] += c[1]; acc[2] += c[2]; acc[3] += 255
            m = ss * ss
            a = acc[3] // m
            if a:
                row += [acc[0] * 255 // acc[3], acc[1] * 255 // acc[3], acc[2] * 255 // acc[3], a]
            else:
                row += [0, 0, 0, 0]
        rows.append(row)
    return rows


if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else "."
    for name, n, mask in (("icon-192.png", 192, False), ("icon-512.png", 512, False),
                          ("icon-maskable-512.png", 512, True)):
        png(os.path.join(out, name), n, n, render(n, mask))
        print(name)
