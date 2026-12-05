#!/usr/bin/env python3
"""
KB884L Control - tiny replacement for the Havit KB884L / KB884L Pro driver (RGB + screen clock).

Three ways to reach the keyboard. Auto mode tries them in this order and falls through to the
next one if a connection fails (or force one with --via):

  dongle  2.4G receiver 0C45:FEFE, interface MI_03 (usage page 0xFF60), 33-byte OUTPUT reports.
          VERIFIED on hardware (clock + lighting), protocol taken from the official
          "KB884L Pro Gaming Keyboard Driver" 1.0.0.1 (see PROTOCOL_24G_NOTES.md).
  usb     KB884L Pro by cable, 0C45:8009, 65-byte OUTPUT reports, same AA packets as the dongle
          (same driver functions). Not yet tested on hardware.
  legacy  older KB884L by cable, 05AC:024F MI_03 (usage page 0xFF13), 65-byte FEATURE reports,
          protocol from the original KB884L DeviceDriver.exe. Not yet tested on hardware.

AA packets (dongle / usb), report id first:
  00 AA cmd len 00 00 00 00 00 data[len] ...      reply: 55 cmd len ...
  Online query: 00 AA 10 18                        reply[24 after 0x55] == 2 -> keyboard online
  Lighting:     00 AA 23 10 ... mode R G B FF 00 00 00 colorful brightness speed direction 00 00 AA 55
  Clock:        00 AA 34 0A ... 00 screen 5A YY MM DD hh mm ss weekday(0=Sun) AA 55

Screen GIF (160x96, up to 255 frames, layout from the Pro driver + its mui.dll):
  data block: frame count, delays (2 ms units), header 0xFF up to byte 256, RGB565 LE frames
  cable:  4105-byte reports  AA 50 i_lo i_hi n_lo n_hi 00 00 + 4096 bytes   (what the driver uses)
  2.4G:   33-byte reports    00 80|i>>16 i_lo i_mid + 28 bytes + 00         (driver code exists but
          the driver hides the GIF page in wireless mode for this keyboard. Tested: every packet
          is confirmed, but the screen doesn't change. Command line only: --via dongle --gif)

Only uses the Python standard library + Windows' built-in hid.dll / cfgmgr32.dll / kernel32.dll.

Usage:
    python kb884l_control.py                       # open the GUI
    python kb884l_control.py --sync                # sync the screen clock and exit (good for startup)
    python kb884l_control.py --mode Static --color 0000ff --brightness 3 --speed 3
    python kb884l_control.py --list                # show keyboard / dongle interfaces that were found
    python kb884l_control.py --dry-run --sync      # print packets, don't send
    python kb884l_control.py --via dongle --sync   # force a connection type (auto, dongle, usb, legacy)
"""

import argparse
import colorsys
import datetime
import json
import os
import queue
import random
import sys
import threading
import time

AA55 = bytes([0xAA, 0x55])
CMD_DELAY = 0.035  # seconds between commands (cmd_delaytime="35" in the Pro driver config)

# (vid, pid) per connection type
DONGLE_ID = (0x0C45, 0xFEFE)
PRO_USB_ID = (0x0C45, 0x8009)
LEGACY_ID = (0x05AC, 0x024F)

# ------------------------------------------------------------------ protocol

# capability flags per mode (config_func column of the driver's t_light_data table)
F_BRIGHT, F_SPEED, F_DIR, F_DIR4, F_PALETTE, F_RAINBOW = 0x01, 0x02, 0x04, 0x08, 0x10, 0x20

MODES = [
    # (id, name, flags) - identical in the old KB884L driver and the KB884L Pro driver
    (0, "LED Off", 0x00),
    (1, "Static", 0x31),
    (2, "SingleOn", 0x33),
    (3, "SingleOff", 0x33),
    (4, "Glittering", 0x33),
    (5, "Falling", 0x33),
    (6, "Colourful", 0x03),
    (7, "Breath", 0x33),
    (8, "Spectrum", 0x03),
    (9, "Outward", 0x33),
    (10, "Scrolling", 0x3B),
    (11, "Rolling", 0x37),
    (12, "Rotating", 0x37),
    (13, "Explode", 0x33),
    (14, "Launch", 0x33),
    (15, "Ripples", 0x33),
    (16, "Flowing", 0x37),
    (17, "Pulsating", 0x33),
    (18, "Tilt", 0x37),
    (19, "Shuttle", 0x33),
]
MODE_BY_NAME = {name.lower(): (mid, name, flags) for mid, name, flags in MODES}
MODE_BY_NAME["fluttering"] = MODE_BY_NAME["falling"]  # name used by the Pro driver

# KB884L Pro driver: sliders 0..brightness_max / 0..speed_max (both 6, default 3);
# direction buttons store 0..3 (two-way modes use 0/1).
BRIGHT_RANGE = (0, 6)
SPEED_RANGE = (0, 6)
DIR_RANGE = (0, 3)
# original KB884L driver (legacy wired path): brightness 0..5, speed 1..5, direction 1..4
LEGACY_BRIGHT_RANGE = (0, 5)
LEGACY_SPEED_RANGE = (1, 5)


def _clamp(v, lo_hi):
    return max(lo_hi[0], min(lo_hi[1], int(v)))


def _lighting_block(mode, r, g, b, rainbow, brightness, speed, direction, byte4):
    """16-byte lighting block shared by both protocols (values already range-checked)."""
    m = bytearray(16)
    m[0] = mode & 0xFF
    if mode != 0:
        m[1], m[2], m[3] = r & 0xFF, g & 0xFF, b & 0xFF
        m[4] = byte4
        m[8] = 1 if rainbow else 0
        m[9] = brightness & 0xFF
        m[10] = speed & 0xFF
        m[11] = direction & 0xFF
    m[14:16] = AA55
    return m


def _clock_fields(dt, screen):
    return [dt.year % 2000, dt.month, dt.day, dt.hour, dt.minute, dt.second], screen & 0xFF


# ---- AA protocol (2.4G dongle and KB884L Pro by cable)

def _aa(cmd, data, length=None):
    """64-byte payload: AA cmd len 00 00 00 00 00 data..."""
    p = bytearray(64)
    p[0], p[1], p[2] = 0xAA, cmd, len(data) if length is None else length
    p[8:8 + len(data)] = data
    return p


def aa_online_query():
    return _aa(0x10, b"", length=0x18)


def aa_lighting(mode, r=255, g=0, b=0, rainbow=False, brightness=3, speed=3, direction=0):
    """KB884L Pro driver function 0x42B170 (command 0x23). direction 0..3."""
    return [_aa(0x23, _lighting_block(mode, r, g, b, rainbow, _clamp(brightness, BRIGHT_RANGE),
                                      _clamp(speed, SPEED_RANGE), _clamp(direction, DIR_RANGE),
                                      0xFF))]


def aa_clock(dt=None, screen=1):
    """KB884L Pro driver function 0x423BF0 (command 0x34). weekday: 0 = Sunday."""
    dt = dt or datetime.datetime.now()
    ymdhms, scr = _clock_fields(dt, screen)
    data = bytes([0x00, scr, 0x5A] + ymdhms + [(dt.weekday() + 1) % 7])
    p = _aa(0x34, data)
    p[18:20] = AA55
    return [p]


# ---- screen GIF (Pro driver: 0x422E60 by cable, 0x423590 over 2.4G; pixels: mui.dll 0x1003C740)
# Device config: <screen gif_headlength="256" gif_maxframes="255" width="160" height="96" />
SCREEN_W, SCREEN_H = 160, 96
GIF_HEAD = 256
GIF_MAX_FRAMES = 255
GIF_FRAME_BYTES = SCREEN_W * SCREEN_H * 2
GIF_CABLE_REPORT = 0x1009  # the driver uploads by cable on the interface with 4105-byte reports
GIF_CABLE_CHUNK = 4096
GIF_24G_CHUNK = 28


def rgb565(rgb):
    """160x96 RGB bytes -> RGB565 little-endian, row by row (same maths as the driver)."""
    out = bytearray(len(rgb) // 3 * 2)
    j = 0
    for i in range(0, len(rgb), 3):
        v = ((rgb[i] & 0xF8) << 8) | ((rgb[i + 1] & 0xFC) << 3) | (rgb[i + 2] >> 3)
        out[j] = v & 0xFF
        out[j + 1] = v >> 8
        j += 2
    return out


def gif_blob(frames):
    """frames: [(160x96 RGB bytes, delay_ms)] -> the data block the driver uploads:
    byte 0 = frame count, byte 1+i = delay of frame i in 2 ms units, frames from byte 256,
    everything else 0xFF."""
    n = len(frames)
    if not 1 <= n <= GIF_MAX_FRAMES:
        raise ValueError("A GIF for the keyboard needs 1 to %d frames." % GIF_MAX_FRAMES)
    blob = bytearray(b"\xff" * (GIF_HEAD + n * GIF_FRAME_BYTES))
    blob[0] = n
    for i, (rgb, ms) in enumerate(frames):
        blob[1 + i] = max(1, min(255, int(ms) // 2))  # the driver would wrap above 510 ms
        o = GIF_HEAD + i * GIF_FRAME_BYTES
        blob[o:o + GIF_FRAME_BYTES] = rgb565(rgb)
    return blob


def _chunks(blob, size):
    n = -(-len(blob) // size)
    data = bytes(blob) + b"\xff" * (n * size - len(blob))
    return n, [data[i * size:(i + 1) * size] for i in range(n)]


def gif_packets_24g(blob):
    """2.4G (driver 0x423590): payloads (after report id 00) 80|i>>16, i lo, i mid, 28 bytes, 00.
    The keyboard answers 55 i_lo i_mid."""
    n, parts = _chunks(blob, GIF_24G_CHUNK)
    return [bytes([0x80 | (i >> 16 & 0x7F), i & 0xFF, i >> 8 & 0xFF]) + c + b"\0"
            for i, c in enumerate(parts)]


def gif_packets_cable(blob):
    """Cable (driver 0x422E60): AA 50 i_lo i_hi n_lo n_hi 00 00 + 4096 bytes. Answer starts 55."""
    n, parts = _chunks(blob, GIF_CABLE_CHUNK)
    return [bytes([0xAA, 0x50, i & 0xFF, i >> 8 & 0xFF, n & 0xFF, n >> 8 & 0xFF, 0, 0]) + c
            for i, c in enumerate(parts)]


# ---- GIF reading (standard library only)

def _sub_blocks(data, pos):
    out = bytearray()
    while pos < len(data):
        n = data[pos]
        pos += 1
        if n == 0:
            break
        out += data[pos:pos + n]
        pos += n
    return bytes(out), pos


def _lzw_decode(data, min_size, npix):
    clear, eoi = 1 << min_size, (1 << min_size) + 1
    base = [bytes([i]) for i in range(clear)] + [b"", b""]
    table, size, prev = list(base), min_size + 1, None
    out = bytearray()
    buf = bits = 0
    for byte in data:
        buf |= byte << bits
        bits += 8
        while bits >= size:
            code = buf & ((1 << size) - 1)
            buf >>= size
            bits -= size
            if code == clear:
                table, size, prev = list(base), min_size + 1, None
                continue
            if code == eoi:
                return bytes(out[:npix]).ljust(npix, b"\0")
            if prev is None:
                entry = table[code] if code < len(table) else b"\0"
            elif code < len(table):
                entry = table[code]
                if len(table) < 4096:
                    table.append(prev + entry[:1])
            elif code == len(table):
                entry = prev + prev[:1]
                if len(table) < 4096:
                    table.append(entry)
            else:  # damaged data
                return bytes(out[:npix]).ljust(npix, b"\0")
            out += entry
            prev = entry
            if len(table) == (1 << size) and size < 12:
                size += 1
        if len(out) >= npix:
            break
    return bytes(out[:npix]).ljust(npix, b"\0")


def _deinterlace(idx, w, h):
    rows = [r for start, step in ((0, 8), (4, 8), (2, 4), (1, 2)) for r in range(start, h, step)]
    out = bytearray(w * h)
    for i, r in enumerate(rows):
        out[r * w:(r + 1) * w] = idx[i * w:(i + 1) * w]
    return bytes(out)


def decode_gif(data):
    """-> (width, height, [(RGB bytes of the whole picture, delay_ms)]), frames composited like a
    browser does (offsets, transparency, disposal). Transparent background shows as black."""
    import re
    import struct
    if data[:6] not in (b"GIF87a", b"GIF89a"):
        raise ValueError("That file isn't a GIF.")
    W, H, flags = struct.unpack_from("<HHB", data, 6)
    if not W or not H:
        raise ValueError("That GIF has no size.")
    pos, gct = 13, None
    if flags & 0x80:
        n = 2 << (flags & 7)
        gct, pos = data[pos:pos + 3 * n], pos + 3 * n
    canvas = bytearray(W * H * 3)
    frames, gce = [], (0, 0, None)  # delay (1/100 s), disposal, transparent index
    while pos < len(data):
        b = data[pos]
        pos += 1
        if b == 0x21:
            label = data[pos] if pos < len(data) else 0
            blk, pos = _sub_blocks(data, pos + 1)
            if label == 0xF9 and len(blk) >= 4:
                gce = (blk[1] | blk[2] << 8, blk[0] >> 2 & 7, blk[3] if blk[0] & 1 else None)
            continue
        if b != 0x2C:  # trailer 0x3B (or junk after the last frame)
            break
        x, y, w, h, pf = struct.unpack_from("<HHHHB", data, pos)
        pos += 9
        ct = gct
        if pf & 0x80:
            n = 2 << (pf & 7)
            ct, pos = data[pos:pos + 3 * n], pos + 3 * n
        if ct is None:
            ct = bytes(range(256)) * 3  # no palette at all: greyscale-ish fallback
        ct = bytes(ct).ljust(768, b"\0")
        min_size = data[pos]
        lzw, pos = _sub_blocks(data, pos + 1)
        if not w or not h:
            continue
        idx = _lzw_decode(lzw, min_size, w * h)
        if pf & 0x40:
            idx = _deinterlace(idx, w, h)
        delay, disposal, transp = gce
        gce = (0, 0, None)
        saved = bytes(canvas) if disposal == 3 else None
        tr = [bytes(ct[c::3][:256]).ljust(256, b"\0") for c in range(3)]  # palette per channel
        skip = re.compile(re.escape(bytes([transp])) + b"+") if transp is not None else None
        cw = max(0, min(w, W - x))
        for row in range(h):
            cy = y + row
            if cy >= H or cw == 0:
                break
            line = idx[row * w:row * w + cw]
            spans = [(0, cw)]
            if skip is not None and transp in line:
                spans, last = [], 0
                for m in skip.finditer(line):
                    if m.start() > last:
                        spans.append((last, m.start()))
                    last = m.end()
                if last < cw:
                    spans.append((last, cw))
            for s, e in spans:
                seg = line[s:e]
                o = (cy * W + x + s) * 3
                for c in range(3):
                    canvas[o + c:o + (e - s) * 3:3] = seg.translate(tr[c])
        ms = delay * 10 if delay >= 2 else 100  # like browsers: 0/1 means "about 0.1 s"
        frames.append((bytes(canvas), ms))
        if disposal == 2:  # restore that area to the (black) background
            for row in range(h):
                cy = y + row
                if cy >= H or cw == 0:
                    break
                o = (cy * W + x) * 3
                canvas[o:o + cw * 3] = bytes(cw * 3)
        elif disposal == 3 and saved is not None:
            canvas = bytearray(saved)
    if not frames:
        raise ValueError("That GIF has no pictures in it.")
    return W, H, frames


def fit_frame(rgb, w, h, fill=False):
    """Scale a picture to the 160x96 screen: fit inside (black bars) or fill (crop the edges).
    2x2 samples per screen pixel, so shrinking big GIFs doesn't look ragged."""
    sw, sh = SCREEN_W, SCREEN_H
    scale = (max if fill else min)(sw / w, sh / h)
    dw, dh = w * scale, h * scale
    ox, oy = (sw - dw) / 2, (sh - dh) / 2
    out = bytearray(sw * sh * 3)
    offs = (0.25, 0.75)
    for ty in range(sh):
        sys_ = [int((ty + f - oy) / scale) for f in offs]
        if all(v < 0 or v >= h for v in sys_):
            continue
        for tx in range(sw):
            sxs = [int((tx + f - ox) / scale) for f in offs]
            r = g = b = n = 0
            for syv in sys_:
                if 0 <= syv < h:
                    for sxv in sxs:
                        if 0 <= sxv < w:
                            o = (syv * w + sxv) * 3
                            r += rgb[o]
                            g += rgb[o + 1]
                            b += rgb[o + 2]
                            n += 1
            if n:
                o = (ty * sw + tx) * 3
                out[o], out[o + 1], out[o + 2] = r // n, g // n, b // n
    return bytes(out)


def pick_frames(frames, limit):
    """Keep at most `limit` frames, spread evenly; dropped frames' time goes to the kept one."""
    n = len(frames)
    if n <= limit:
        return list(frames)
    keep = [i * n // limit for i in range(limit)] + [n]
    return [(frames[a][0], sum(ms for _, ms in frames[a:b])) for a, b in zip(keep, keep[1:])]


def load_gif_for_screen(path, fill=False, limit=GIF_MAX_FRAMES):
    """-> dict(frames=[(160x96 RGB, delay_ms)], total=frames in the file, size=(w, h))."""
    with open(path, "rb") as f:
        w, h, frames = decode_gif(f.read())
    chosen = pick_frames(frames, max(1, min(GIF_MAX_FRAMES, int(limit))))
    return dict(frames=[(fit_frame(rgb, w, h, fill), ms) for rgb, ms in chosen],
                total=len(frames), size=(w, h))


# ---- legacy feature-report protocol (old KB884L, 05AC:024F)

def _cmd(b0, b1, p8=None):
    p = bytearray(64)
    p[0], p[1] = b0, b1
    if p8 is not None:
        p[8] = p8
    return p


def legacy_lighting(mode, r=255, g=0, b=0, rainbow=False, brightness=5, speed=3, direction=0):
    """Returns list of (payload, read_back) for a lighting change.
    direction is 0-based like the rest of the app; the old protocol uses 1..4, so it's sent +1."""
    m = bytearray(64)
    m[:16] = _lighting_block(mode, r, g, b, rainbow, _clamp(brightness, LEGACY_BRIGHT_RANGE),
                             _clamp(speed, LEGACY_SPEED_RANGE),
                             _clamp(direction, DIR_RANGE) + 1, 0x00)
    return [
        (_cmd(0x04, 0x18), True),        # enter config
        (_cmd(0x04, 0x13, 0x01), True),  # lighting block follows
        (m, False),                      # mode / colour / brightness / speed
        (_cmd(0x04, 0x02), True),        # apply
        (_cmd(0x04, 0xF0), False),       # save / exit
    ]


def legacy_clock(dt=None, screen=1):
    dt = dt or datetime.datetime.now()
    ymdhms, scr = _clock_fields(dt, screen)
    t = bytearray(64)
    t[1], t[2] = scr, 0x5A
    t[3:9] = bytes(ymdhms)
    t[10] = (dt.weekday() + 1) % 7  # 0 = Sunday
    t[62:64] = AA55
    return [
        (_cmd(0x04, 0x18), True),
        (_cmd(0x04, 0x28, 0x01), True),
        (t, True),
        (_cmd(0x04, 0x02), True),  # without this the screen doesn't refresh
    ]


# ------------------------------------------------------------- Windows HID

class KeyboardNotFound(Exception):
    pass


def _hex(b):
    return " ".join("%02X" % x for x in b)


if sys.platform == "win32":
    import ctypes
    import ctypes.wintypes as wt

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    hid = ctypes.WinDLL("hid", use_last_error=True)
    cfgmgr32 = ctypes.WinDLL("cfgmgr32", use_last_error=True)

    INVALID_HANDLE = ctypes.c_void_p(-1).value
    GENERIC_RW = 0x80000000 | 0x40000000
    SHARE_RW = 0x1 | 0x2
    OPEN_EXISTING = 3
    FILE_FLAG_OVERLAPPED = 0x40000000
    ERROR_IO_PENDING = 997
    WAIT_OBJECT_0 = 0

    class GUID(ctypes.Structure):
        _fields_ = [("Data1", ctypes.c_ulong), ("Data2", ctypes.c_ushort),
                    ("Data3", ctypes.c_ushort), ("Data4", ctypes.c_ubyte * 8)]

    HID_GUID = GUID(0x4D1E55B2, 0xF16F, 0x11CF,
                    (ctypes.c_ubyte * 8)(0x88, 0xCB, 0x00, 0x11, 0x11, 0x00, 0x00, 0x30))

    class HIDP_CAPS(ctypes.Structure):
        _fields_ = [("Usage", wt.USHORT), ("UsagePage", wt.USHORT),
                    ("InputReportByteLength", wt.USHORT),
                    ("OutputReportByteLength", wt.USHORT),
                    ("FeatureReportByteLength", wt.USHORT),
                    ("Reserved", wt.USHORT * 17),
                    ("Rest", wt.USHORT * 10)]

    class OVERLAPPED(ctypes.Structure):
        _fields_ = [("Internal", ctypes.c_void_p), ("InternalHigh", ctypes.c_void_p),
                    ("Offset", wt.DWORD), ("OffsetHigh", wt.DWORD), ("hEvent", wt.HANDLE)]

    kernel32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p,
                                     wt.DWORD, wt.DWORD, wt.HANDLE]
    kernel32.CreateFileW.restype = wt.HANDLE
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.BOOL, wt.LPCWSTR]
    kernel32.CreateEventW.restype = wt.HANDLE
    kernel32.ResetEvent.argtypes = [wt.HANDLE]
    kernel32.WriteFile.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD,
                                   ctypes.POINTER(wt.DWORD), ctypes.POINTER(OVERLAPPED)]
    kernel32.ReadFile.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD,
                                  ctypes.POINTER(wt.DWORD), ctypes.POINTER(OVERLAPPED)]
    kernel32.GetOverlappedResult.argtypes = [wt.HANDLE, ctypes.POINTER(OVERLAPPED),
                                             ctypes.POINTER(wt.DWORD), wt.BOOL]
    kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    kernel32.WaitForSingleObject.restype = wt.DWORD
    kernel32.CancelIo.argtypes = [wt.HANDLE]
    for fn in ("HidD_SetFeature", "HidD_GetFeature"):
        getattr(hid, fn).argtypes = [wt.HANDLE, ctypes.c_void_p, wt.ULONG]
        getattr(hid, fn).restype = wt.BOOLEAN
    hid.HidD_GetPreparsedData.argtypes = [wt.HANDLE, ctypes.POINTER(ctypes.c_void_p)]
    hid.HidD_GetPreparsedData.restype = wt.BOOLEAN
    hid.HidD_FreePreparsedData.argtypes = [ctypes.c_void_p]
    hid.HidP_GetCaps.argtypes = [ctypes.c_void_p, ctypes.POINTER(HIDP_CAPS)]
    hid.HidP_GetCaps.restype = wt.ULONG
    hid.HidD_GetProductString.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.ULONG]
    hid.HidD_GetProductString.restype = wt.BOOLEAN
    hid.HidD_FlushQueue.argtypes = [wt.HANDLE]
    hid.HidD_FlushQueue.restype = wt.BOOLEAN
    cfgmgr32.CM_Get_Device_Interface_List_SizeW.argtypes = [
        ctypes.POINTER(wt.DWORD), ctypes.POINTER(GUID), wt.LPCWSTR, wt.DWORD]
    cfgmgr32.CM_Get_Device_Interface_ListW.argtypes = [
        ctypes.POINTER(GUID), wt.LPCWSTR, ctypes.c_void_p, wt.DWORD, wt.DWORD]

    def _hid_paths():
        size = wt.DWORD(0)
        if cfgmgr32.CM_Get_Device_Interface_List_SizeW(
                ctypes.byref(size), ctypes.byref(HID_GUID), None, 0) != 0:
            return []
        buf = ctypes.create_string_buffer(size.value * 2)
        if cfgmgr32.CM_Get_Device_Interface_ListW(
                ctypes.byref(HID_GUID), None, buf, size.value, 0) != 0:
            return []
        return [p for p in buf.raw.decode("utf-16-le").split("\0") if p]

    def _open(path, access, flags=0):
        h = kernel32.CreateFileW(path, access, SHARE_RW, None, OPEN_EXISTING, flags, None)
        return None if h in (None, INVALID_HANDLE) else h

    def list_interfaces():
        """Read-only scan (handles opened with access 0, nothing is sent).
        Returns dicts: path, vidpid, usage_page, usage, in_len, out_len, feat_len, product."""
        tags = {"VID_%04X&PID_%04X" % i: i for i in (DONGLE_ID, PRO_USB_ID, LEGACY_ID)}
        out = []
        for p in _hid_paths():
            up = p.upper()
            ident = next((v for t, v in tags.items() if t in up), None)
            if ident is None:
                continue
            h = _open(p, 0)
            if h is None:
                continue
            try:
                pp = ctypes.c_void_p()
                if not (hid.HidD_GetPreparsedData(h, ctypes.byref(pp)) and pp):
                    continue
                c = HIDP_CAPS()
                hid.HidP_GetCaps(pp, ctypes.byref(c))
                hid.HidD_FreePreparsedData(pp)
                name = ctypes.create_unicode_buffer(128)
                prod = name.value if hid.HidD_GetProductString(h, name, 256) else ""
                out.append(dict(path=p, vidpid=ident, usage_page=c.UsagePage, usage=c.Usage,
                                in_len=c.InputReportByteLength,
                                out_len=c.OutputReportByteLength,
                                feat_len=c.FeatureReportByteLength, product=prod))
            finally:
                kernel32.CloseHandle(h)
        return out

    def _candidates(kind, found):
        if kind == "dongle":
            # same rule as the Pro driver: 33-byte in/out vendor interface of the receiver
            return [i for i in found if i["vidpid"] == DONGLE_ID and i["usage_page"] == 0xFF60
                    and i["out_len"] == 33 and i["in_len"] == 33]
        if kind == "usb":
            # Pro driver keeps 65-byte output interfaces except usage page 0xFF59
            return [i for i in found if i["vidpid"] == PRO_USB_ID and i["out_len"] == 65
                    and i["usage_page"] != 0xFF59]
        if kind == "legacy":
            c = [i for i in found if i["vidpid"] == LEGACY_ID and i["usage_page"] == 0xFF13
                 and i["feat_len"] == 65 and "DONGLE" not in i["product"].upper()]
            c.sort(key=lambda i: "&MI_03" not in i["path"].upper())
            return c
        raise ValueError(kind)

    class AAKeyboard:
        """AA protocol over HID output reports (2.4G dongle or KB884L Pro by cable)."""

        def __init__(self, kind, info):
            self.kind, self.path = kind, info["path"]
            self.out_len, self.in_len = info["out_len"], info["in_len"]
            self.h = _open(self.path, GENERIC_RW, FILE_FLAG_OVERLAPPED)
            if self.h is None:
                raise KeyboardNotFound(
                    "Found the %s but couldn't open it (error %d). Close the official Havit "
                    "driver and try again." % (kind, ctypes.get_last_error()))
            self.ev = kernel32.CreateEventW(None, True, False, None)
            hid.HidD_FlushQueue(self.h)
            self.verbose = False

        def close(self):
            if self.h:
                kernel32.CloseHandle(self.h)
                kernel32.CloseHandle(self.ev)
                self.h = None

        def _io(self, fn, buf, size, timeout_ms):
            ov = OVERLAPPED()
            ov.hEvent = self.ev
            kernel32.ResetEvent(self.ev)
            n = wt.DWORD()
            if not fn(self.h, buf, size, None, ctypes.byref(ov)):
                err = ctypes.get_last_error()
                if err != ERROR_IO_PENDING:
                    raise IOError("HID I/O failed (error %d)" % err)
                if kernel32.WaitForSingleObject(self.ev, timeout_ms) != WAIT_OBJECT_0:
                    kernel32.CancelIo(self.h)
                    kernel32.GetOverlappedResult(self.h, ctypes.byref(ov), ctypes.byref(n), True)
                    return None
            if not kernel32.GetOverlappedResult(self.h, ctypes.byref(ov), ctypes.byref(n), True):
                raise IOError("HID I/O failed (error %d)" % ctypes.get_last_error())
            return n.value

        def transact(self, payload, timeout=1.0):
            """Write one report (00 + payload, cut/padded to the report size) and wait for the
            keyboard's reply 55 cmd len. Returns the reply payload (without report id) or None."""
            report = (bytes([0]) + bytes(payload) + bytes(self.out_len))[:self.out_len]
            buf = ctypes.create_string_buffer(report, len(report))
            if self._io(kernel32.WriteFile, buf, len(report), 2000) is None:
                raise IOError("Timed out sending to the %s." % self.kind)
            if self.verbose:
                print("  >", _hex(report))
            if not self.in_len:
                return bytes([0x55]) + bytes(payload[1:3])  # interface has no input reports
            end = time.time() + timeout
            rb = ctypes.create_string_buffer(max(65, self.in_len))
            while time.time() < end:
                n = self._io(kernel32.ReadFile, rb, self.in_len, 100)
                if not n:
                    continue
                r = rb.raw[1:n] if rb.raw[0] == 0 else rb.raw[:n]
                if self.verbose:
                    print("  <", _hex(r))
                if len(r) > 2 and r[0] == 0x55 and r[1] == payload[1] and r[2] == payload[2]:
                    return r
            return None

        def check_online(self):
            r = self.transact(aa_online_query())
            if r is None or len(r) <= 24 or r[24] != 2:
                raise KeyboardNotFound(
                    "The 2.4G receiver answered, but the keyboard is not connected. Switch the "
                    "keyboard to 2.4G mode and press a key to wake it, then try again.")

        def send(self, packets):
            if self.kind == "dongle":
                self.check_online()
            for p in packets:
                time.sleep(CMD_DELAY)
                if self.transact(p) is None:
                    raise IOError("The keyboard did not confirm the command (no reply).")

        def lighting(self, *a, **k):
            self.send(aa_lighting(*a, **k))

        def clock(self, *a, **k):
            self.send(aa_clock(*a, **k))

        def _write(self, payload):
            report = (bytes([0]) + bytes(payload) + bytes(self.out_len))[:self.out_len]
            buf = ctypes.create_string_buffer(report, len(report))
            if self._io(kernel32.WriteFile, buf, len(report), 3000) is None:
                raise IOError("Timed out sending to the %s." % self.kind)
            if self.verbose:
                print("  >", _hex(report[:40]), "..." if len(report) > 40 else "")

        def _wait55(self, timeout):
            """Cable GIF upload: the driver only checks that the answer starts with 55."""
            if not self.in_len:
                return True
            rb = ctypes.create_string_buffer(max(65, self.in_len))
            end = time.time() + timeout
            while time.time() < end:
                n = self._io(kernel32.ReadFile, rb, self.in_len, 200)
                if n:
                    r = rb.raw[1:n] if rb.raw[0] == 0 else rb.raw[:n]
                    if self.verbose:
                        print("  <", _hex(r[:16]))
                    if r[:1] == b"\x55":
                        return True
            return False

        def upload_gif(self, blob, progress=None, cancel=None):
            """Send the screen data block the way the official driver does on this connection.
            Stops at the first packet the keyboard doesn't confirm."""
            if self.kind == "dongle":
                self.check_online()
                packets = gif_packets_24g(blob)
            else:
                packets = gif_packets_cable(blob)
            total = len(packets)
            for i, p in enumerate(packets):
                if cancel is not None and cancel.is_set():
                    raise GifCancelled("Upload cancelled after %d of %d packets - the screen may "
                                       "show a broken picture until a GIF is uploaded in full."
                                       % (i, total))
                ok = False
                for _ in range(3):  # resending the same numbered packet is harmless
                    if self.kind == "dongle":
                        ok = self.transact(p, timeout=0.5) is not None
                    else:
                        hid.HidD_FlushQueue(self.h)
                        self._write(p)
                        time.sleep(0.005)
                        ok = self._wait55(5.0)
                    if ok:
                        break
                if not ok:
                    raise IOError("The keyboard stopped answering at packet %d of %d, so the upload "
                                  "was stopped. %s" % (i + 1, total, "Over 2.4G the keyboard may "
                                  "not accept GIFs - try the USB cable." if self.kind == "dongle"
                                  else ""))
                if progress:
                    progress(i + 1, total)
                if self.kind == "dongle":
                    time.sleep(0.002)

    class LegacyKeyboard:
        """Feature-report protocol of the original KB884L driver (05AC:024F)."""
        kind = "legacy"

        def __init__(self, kind, info):
            self.path = info["path"]
            self.h = _open(self.path, GENERIC_RW)
            if self.h is None:
                raise KeyboardNotFound(
                    "Found the keyboard but couldn't open it (error %d). "
                    "Close the official Havit driver and try again." % ctypes.get_last_error())
            self.verbose = False

        def close(self):
            if self.h:
                kernel32.CloseHandle(self.h)
                self.h = None

        def send(self, packets):
            for payload, read_back in packets:
                buf = (ctypes.c_ubyte * 65)(0, *payload[:64])
                if self.verbose:
                    print("  >", _hex(bytes(buf)))
                if not hid.HidD_SetFeature(self.h, buf, 65):
                    raise IOError("SetFeature failed (error %d)" % ctypes.get_last_error())
                time.sleep(CMD_DELAY)
                if read_back:
                    rb = (ctypes.c_ubyte * 65)()
                    hid.HidD_GetFeature(self.h, rb, 65)

        def lighting(self, *a, **k):
            self.send(legacy_lighting(*a, **k))

        def clock(self, *a, **k):
            self.send(legacy_clock(*a, **k))

    def available(via="auto"):
        """[(kind, interface info)] to try, in order. auto: 2.4G receiver (verified) first,
        then KB884L Pro by cable, then old KB884L by cable."""
        found = list_interfaces()
        kinds = AUTO_ORDER if via == "auto" else [via]
        return [(k, _candidates(k, found)[0]) for k in kinds if _candidates(k, found)]

    def open_keyboard(kind, info):
        return (LegacyKeyboard if kind == "legacy" else AAKeyboard)(kind, info)

    def gif_targets(via="auto"):
        """Where a GIF can go, best first: the cable's 4105-byte screen interface (what the
        official driver uses), then the 2.4G receiver (driver code exists, untested here)."""
        found = list_interfaces()
        out = []
        if via in ("auto", "usb"):
            out += [("usb", i) for i in found
                    if i["vidpid"] == PRO_USB_ID and i["out_len"] == GIF_CABLE_REPORT]
        if via in ("auto", "dongle"):
            out += [("dongle", i) for i in _candidates("dongle", found)]
        return out

else:
    def gif_targets(via="auto"):
        return []

    def list_interfaces():
        return []

    def available(via="auto"):
        return []

    def open_keyboard(kind, info):
        raise KeyboardNotFound("This app only talks to the keyboard on Windows.")


AUTO_ORDER = ["dongle", "usb", "legacy"]


def _run(via, verbose, op):
    """Run op(keyboard) on the first connection that works; with auto, a failing connection
    (e.g. receiver plugged in but keyboard on cable or asleep) falls through to the next one."""
    targets = available(via)
    if not targets:
        raise KeyboardNotFound(
            "KB884L not found. Plug in the 2.4G receiver (or the cable) and close the "
            "official Havit driver if it's running.")
    errors = []
    for kind, info in targets:
        try:
            kb = open_keyboard(kind, info)
            try:
                kb.verbose = verbose
                op(kb)
                return kind
            finally:
                kb.close()
        except (KeyboardNotFound, IOError) as e:
            errors.append(e)
    if len(errors) == 1:
        raise errors[0]
    raise KeyboardNotFound(" / ".join(str(e) for e in errors))


def dry_run(via, what, **kw):
    """Print the packets for the given connection type without touching the device."""
    if via == "auto":
        targets = available("auto")
        via = targets[0][0] if targets else "dongle"
    print("(dry run, %s protocol - nothing is sent)" % via)
    if via == "legacy":
        pk = legacy_lighting(**kw) if what == "lighting" else legacy_clock(**kw)
        for payload, rb in pk:
            print("00 " + _hex(payload), "(read back)" if rb else "")
    else:
        size = 33 if via == "dongle" else 65
        pk = aa_lighting(**kw) if what == "lighting" else aa_clock(**kw)
        for p in pk:
            print(_hex((bytes([0]) + bytes(p))[:size]))


def set_lighting(via="auto", verbose=False, **kw):
    return _run(via, verbose, lambda kb: kb.lighting(**kw))


def sync_clock(via="auto", verbose=False, **kw):
    return _run(via, verbose, lambda kb: kb.clock(**kw))


class GifCancelled(Exception):
    pass


def upload_gif(via="auto", verbose=False, blob=b"", progress=None, cancel=None):
    """Upload a screen data block (see gif_blob). Returns the connection kind used."""
    targets = gif_targets(via)
    if not targets:
        raise KeyboardNotFound("No connection for the screen GIF found. Plug in the USB cable "
                               "(or the 2.4G receiver) and close the official Havit driver.")
    kind, info = targets[0]
    kb = open_keyboard(kind, info)
    try:
        kb.verbose = verbose
        kb.upload_gif(blob, progress, cancel)
    finally:
        kb.close()
    return kind


def gif_seconds(nframes, kind):
    """Rough upload time. 2.4G: ~1100 confirmed packets per frame."""
    size = GIF_HEAD + nframes * GIF_FRAME_BYTES
    if kind == "dongle":
        return -(-size // GIF_24G_CHUNK) * 0.0135  # measured: 1107 packets in ~15 s
    return -(-size // GIF_CABLE_CHUNK) * 0.03


def _fmt_secs(s):
    s = int(s + 0.5)
    if s < 5:
        return "a few seconds"
    return "%d s" % s if s < 90 else "%d min" % round(s / 60) if s < 5400 else "%.1f h" % (s / 3600)


KIND_LABEL = {"dongle": "2.4G receiver", "usb": "USB cable", "legacy": "USB cable (old model)"}


# --------------------------------------------------------------------- GUI

SETTINGS_PATH = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"),
                             "KB884L Control", "settings.json")

# Colours sent to the keyboard are fully saturated: LEDs wash out pale shades.
THEMES = {
    "default": dict(
        bg="#14161b", header="#1b1e25", card="#1e222a", fg="#e9ebef", muted="#9aa1ac",
        accent="#4f8cff", accent_hover="#6a9fff", accent_fg="#ffffff", trough="#2a2f39",
        border="#2e3440", ok="#3ddc84", err="#ff5f56", title="KB884L Control",
        presets=[("Red", "#ff0000"), ("Orange", "#ff5000"), ("Yellow", "#ffc800"),
                 ("Green", "#00ff30"), ("Cyan", "#00e0ff"), ("Blue", "#0030ff"),
                 ("Purple", "#9000ff"), ("Pink", "#ff2090"), ("White", "#ffffff")]),
    "christmas": dict(
        bg="#0d2418", header="#8e0c1f", card="#143423", fg="#fff8e7", muted="#b8cdb9",
        accent="#c8102e", accent_hover="#e0243f", accent_fg="#ffffff", trough="#22503a",
        border="#2c5c44", ok="#7dff9b", err="#ff8a80", gold="#f2c14e",
        title="KB884L Control  ❄  Merry Christmas",
        presets=[("Santa red", "#ff0000"), ("Holly green", "#00ff20"), ("Gold", "#ffa000"),
                 ("Snow white", "#ffffff"), ("Pine", "#007a1c"), ("Cranberry", "#c0002a"),
                 ("Ice blue", "#70c8ff"), ("Candle", "#ff6a10")]),
}
TWINKLE_COLOURS = ["#ff0000", "#00ff20", "#ffa000", "#ffffff"]  # red, green, gold, white
XMAS_COLOURS = ["#ff0000", "#00ff20", "#ffffff"]  # "Christmas colours": red, green, white
# seconds per colour for "Christmas colours", by the Speed slider (0 = slowest .. 6 = fastest);
# kept >= 2 s so the keyboard isn't flooded with commands
XMAS_SECS = [10, 8, 6, 5, 4, 3, 2]


def load_settings():
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_settings(d):
    try:
        os.makedirs(os.path.dirname(SETTINGS_PATH), exist_ok=True)
        with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=2)
    except OSError:
        pass


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "KB884L Control"


def _startup_command():
    """Command Windows runs at login: sync the clock silently (retrying while the keyboard wakes)."""
    if getattr(sys, "frozen", False):  # the packaged .exe
        return '"%s" --sync --retry' % sys.executable
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return '"%s" "%s" --sync --retry' % (pyw if os.path.exists(pyw) else sys.executable,
                                         os.path.abspath(__file__))


def get_autostart():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, RUN_NAME)
            return True
    except OSError:
        return False


def set_autostart(on):
    """Add/remove the per-user 'run at login' entry (HKCU, no admin rights needed)."""
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, _startup_command())
        else:
            try:
                winreg.DeleteValue(k, RUN_NAME)
            except FileNotFoundError:
                pass


def resource_path(name):
    """File shipped next to the script, or inside the one-file .exe."""
    return os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))), name)


def _hex_rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def _valid_hex(h):
    try:
        return len(h.lstrip("#")) == 6 and _hex_rgb(h) is not None
    except ValueError:
        return False


class _Slider:
    """Flat slider drawn on a canvas: filled track, round knob, value on the right."""
    W, H, PAD = 300, 26, 10

    def __init__(self, app, parent, var, rng, on_change=None):
        self.app, self.var, self.rng, self.on_change = app, var, rng, on_change
        self.enabled = True
        T = app.T
        self.cv = app.tk.Canvas(parent, width=self.W, height=self.H, bg=T["card"],
                                highlightthickness=0, cursor="hand2")
        for ev in ("<Button-1>", "<B1-Motion>"):
            self.cv.bind(ev, self._click)
        self.cv.bind("<MouseWheel>", lambda e: self._set(self.var.get() + (1 if e.delta > 0 else -1)))
        self.draw()

    def grid(self, **kw):
        self.cv.grid(**kw)

    def config(self, state="normal", **_):
        self.enabled = state != "disabled"
        self.cv.config(cursor="hand2" if self.enabled else "arrow")
        self.draw()

    def _x(self, v):
        lo, hi = self.rng
        return self.PAD + (self.W - 44 - self.PAD) * (v - lo) / (hi - lo)

    def _click(self, e):
        lo, hi = self.rng
        frac = (e.x - self.PAD) / (self.W - 44 - self.PAD)
        self._set(round(lo + frac * (hi - lo)))

    def _set(self, v):
        if not self.enabled:
            return
        v = _clamp(v, self.rng)
        if v != self.var.get():
            self.var.set(v)
            self.draw()
            if self.on_change:
                self.on_change()

    def draw(self):
        T, cv = self.app.T, self.cv
        cv.delete("all")
        y = self.H // 2
        x0, x1, xv = self._x(self.rng[0]), self._x(self.rng[1]), self._x(self.var.get())
        on = T["accent"] if self.enabled else T["border"]
        cv.create_line(x0, y, x1, y, fill=T["trough"], width=6, capstyle="round")
        cv.create_line(x0, y, xv, y, fill=on, width=6, capstyle="round")
        for v in range(self.rng[0], self.rng[1] + 1):  # step ticks
            cv.create_oval(self._x(v) - 1, y + 7, self._x(v) + 1, y + 9, fill=T["border"],
                           outline="")
        cv.create_oval(xv - 8, y - 8, xv + 8, y + 8, fill=T["fg"] if self.enabled else
                       T["trough"], outline=on, width=2)
        cv.create_text(self.W - 14, y, text=str(self.var.get()), font=("Segoe UI", 10),
                       fill=T["fg"] if self.enabled else T["muted"])


class App:
    W = 460  # width of one column
    HW = 2 * W  # window width (two columns)

    def __init__(self, via="auto"):
        import tkinter as tk
        self.tk, self.via = tk, via
        self.root = tk.Tk()
        self.root.title("KB884L Control")
        self.root.resizable(False, False)
        try:
            self.root.iconbitmap(default=resource_path("kb884l.ico"))
        except tk.TclError:
            pass

        s = load_settings()
        self.autostart = tk.BooleanVar(value=sys.platform == "win32" and get_autostart())
        mode = s.get("mode", "Static")
        self.xmas = tk.BooleanVar(value=s.get("theme") == "christmas")
        self.mode = tk.StringVar(value=mode if mode.lower() in MODE_BY_NAME else "Static")
        self.color = s.get("color", "#ff0000") if _valid_hex(s.get("color", "")) else "#ff0000"
        self.rainbow = tk.BooleanVar(value=bool(s.get("rainbow", False)))
        self.bright = tk.IntVar(value=_clamp(s.get("brightness", 3), BRIGHT_RANGE))
        self.speed = tk.IntVar(value=_clamp(s.get("speed", 3), SPEED_RANGE))
        self.direction = tk.IntVar(value=_clamp(s.get("direction", 0), DIR_RANGE))
        self.auto_sync = tk.BooleanVar(value=bool(s.get("auto_sync", True)))
        self.twinkle = tk.BooleanVar(value=False)
        self.xmas_colours = tk.BooleanVar(value=bool(s.get("xmas_colours", False)))
        self.cycle_colours, self.cycle_secs = None, None
        self.twinkle_secs = tk.IntVar(value=max(3, int(s.get("twinkle_secs", 10))))
        self.status = tk.StringVar(value="Ready.")
        self.conn = tk.StringVar(value="Looking for the keyboard...")
        self.last_sync = tk.StringVar(value="Not synced yet")
        self.gif_fill = tk.BooleanVar(value=bool(s.get("gif_fill", False)))
        self.gif_max = tk.IntVar(value=_clamp(s.get("gif_max", 60), (1, GIF_MAX_FRAMES)))
        self.gif_path = s.get("gif_path", "")
        self.gif = None  # dict(frames=[(160x96 RGB, ms)], total, size) of the chosen GIF
        self.gif_imgs, self.gif_anim_job, self.gif_anim_i = [], None, 0
        self.gif_busy, self.gif_loading, self.gif_prog, self.gif_t0 = False, 0, (0, 1), 0
        self.gif_cancel_ev, self.gif_resume = None, False

        self.jobs, self.results = queue.Queue(), queue.Queue()
        threading.Thread(target=self._worker, daemon=True).start()
        self.twinkle_job = None
        self.twinkle_i = 0
        self.preview_color = None  # colour shown while twinkling
        self.snow_gen = 0
        self.conn_ok = False

        self.build()
        self.root.after(100, self._poll)
        self.root.after(200, self._refresh_conn)
        self.root.after(500, self._auto_sync)  # sync once on start
        if self.xmas_colours.get() and self.mode.get() != "LED Off":
            self.root.after(1500, self._apply)  # resume Christmas colours (needs the app open)
        if self.gif_path and os.path.isfile(self.gif_path):
            self._gif_reload(quiet=True)  # show the last chosen GIF again (preview only)
        self._tick()

    # ---------------------------------------------------------- background work
    def _worker(self):
        """Talks to the keyboard on its own thread so the window never freezes."""
        while True:
            fn, kw, cb = self.jobs.get()
            try:
                res = (True, fn(self.via, **kw))
            except Exception as e:  # report in the status bar
                res = (False, e)
            self.results.put((cb, res))

    def _submit(self, fn, cb, **kw):
        self.jobs.put((fn, kw, cb))

    def _poll(self):
        try:
            while True:
                cb, (ok, val) = self.results.get_nowait()
                cb(ok, val)
        except queue.Empty:
            pass
        if self.gif_busy:
            self._gif_draw_progress()
        self.root.after(100, self._poll)

    # ---------------------------------------------------------- settings
    def _save(self):
        save_settings(dict(
            theme="christmas" if self.xmas.get() else "default", mode=self.mode.get(),
            color=self.color, rainbow=self.rainbow.get(), brightness=self.bright.get(),
            speed=self.speed.get(), direction=self.direction.get(),
            auto_sync=self.auto_sync.get(), twinkle_secs=self._int(self.twinkle_secs, 10),
            xmas_colours=self.xmas_colours.get(), gif_fill=self.gif_fill.get(),
            gif_max=self._int(self.gif_max, 60), gif_path=self.gif_path))

    def _int(self, var, default):
        try:
            return int(var.get())
        except (ValueError, self.tk.TclError):
            return default

    # ---------------------------------------------------------- widgets
    def _card(self, parent, title, row, padx=14):
        tk, T = self.tk, self.T
        outer = tk.Frame(parent, bg=T["border"])
        outer.grid(row=row, column=0, sticky="ew", padx=padx, pady=(0, 12))
        card = tk.Frame(outer, bg=T["card"], padx=14, pady=12)
        card.pack(fill="both", padx=1, pady=1)
        tk.Label(card, text=title, bg=T["card"], fg=T.get("gold", T["fg"]),
                 font=("Segoe UI Semibold", 11)).grid(row=0, column=0, columnspan=3,
                                                       sticky="w", pady=(0, 8))
        card.columnconfigure(1, weight=1)
        return card

    def _label(self, parent, text, row, col=0, muted=True, **grid):
        T = self.T
        lab = self.tk.Label(parent, text=text, bg=T["card"], fg=T["muted"] if muted else T["fg"],
                            font=("Segoe UI", 9 if muted else 10))
        lab.grid(row=row, column=col, sticky=grid.pop("sticky", "w"), **grid)
        return lab

    def _button(self, parent, text, cmd, primary=False):
        T = self.T
        bg = T["accent"] if primary else T["trough"]
        hover = T["accent_hover"] if primary else T["border"]
        b = self.tk.Button(parent, text=text, command=cmd, bg=bg, fg=T["accent_fg"] if primary
                           else T["fg"], activebackground=hover, activeforeground=T["fg"],
                           relief="flat", bd=0, padx=14, pady=7, cursor="hand2",
                           font=("Segoe UI Semibold" if primary else "Segoe UI", 10))
        b.bind("<Enter>", lambda e: b.config(bg=hover) if b["state"] != "disabled" else None)
        b.bind("<Leave>", lambda e: b.config(bg=bg if b["state"] != "disabled" else T["trough"]))
        return b

    def _check(self, parent, text, var, cmd=None):
        T = self.T
        return self.tk.Checkbutton(parent, text=text, variable=var, command=cmd, bg=T["card"],
                                   fg=T["fg"], activebackground=T["card"],
                                   activeforeground=T["fg"], selectcolor=T["trough"],
                                   highlightthickness=0, bd=0, font=("Segoe UI", 10),
                                   cursor="hand2")

    def _scale(self, parent, var, rng):
        return _Slider(self, parent, var, rng, on_change=self._draw_preview)

    # ---------------------------------------------------------- layout
    def build(self):
        tk = self.tk
        from tkinter import ttk
        for w in self.root.winfo_children():
            w.destroy()
        T = self.T = THEMES["christmas" if self.xmas.get() else "default"]
        root = self.root
        root.configure(bg=T["bg"])

        st = ttk.Style(root)
        try:
            st.theme_use("clam")
        except tk.TclError:
            pass
        st.configure("K.TCombobox", fieldbackground=T["trough"], background=T["trough"],
                     foreground=T["fg"], arrowcolor=T["fg"], bordercolor=T["border"],
                     lightcolor=T["trough"], darkcolor=T["trough"], padding=4)
        st.map("K.TCombobox", fieldbackground=[("readonly", T["trough"])],
               foreground=[("readonly", T["fg"])], selectbackground=[("readonly", T["trough"])],
               selectforeground=[("readonly", T["fg"])])
        root.option_add("*TCombobox*Listbox.background", T["card"])
        root.option_add("*TCombobox*Listbox.foreground", T["fg"])
        root.option_add("*TCombobox*Listbox.selectBackground", T["accent"])
        root.option_add("*TCombobox*Listbox.font", ("Segoe UI", 10))

        # ---- header (with snow in the Christmas theme)
        self.header = tk.Canvas(root, width=self.HW, height=70, bg=T["header"],
                                highlightthickness=0)
        self.header.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 12))
        left = tk.Frame(root, bg=T["bg"])
        left.grid(row=1, column=0, sticky="n")
        right = tk.Frame(root, bg=T["bg"])
        right.grid(row=1, column=1, sticky="n")
        self.header.create_text(16, 26, text=T["title"], anchor="w", fill=T["fg"] if not
                                self.xmas.get() else "#ffffff", font=("Segoe UI Semibold", 14))
        self.conn_dot = self.header.create_oval(17, 46, 25, 54, fill=T["muted"], outline="")
        self.conn_text = self.header.create_text(32, 50, text=self.conn.get(), anchor="w",
                                                 fill="#f0f0f0" if self.xmas.get()
                                                 else T["muted"], font=("Segoe UI", 9))
        if self.xmas.get():
            self._start_snow()
        self._show_conn()

        # ---- lighting card
        c = self._card(left, "RGB lighting", 0, padx=(14, 6))
        self._label(c, "Effect", 1)
        box = ttk.Combobox(c, textvariable=self.mode, state="readonly", width=22,
                           style="K.TCombobox", values=[m[1] for m in MODES],
                           font=("Segoe UI", 10))
        box.grid(row=1, column=1, columnspan=2, sticky="w", pady=3)
        box.bind("<<ComboboxSelected>>", lambda e: self._mode_changed())

        self._label(c, "Colour", 2, sticky="nw", pady=(8, 0))
        sw = tk.Frame(c, bg=T["card"])
        sw.grid(row=2, column=1, columnspan=2, sticky="w", pady=(6, 0))
        self.swatches = []
        for i, (name, hexc) in enumerate(T["presets"]):
            cv = tk.Canvas(sw, width=28, height=28, bg=T["card"], highlightthickness=0,
                           cursor="hand2")
            cv.grid(row=0, column=i, padx=(0, 4))
            cv.bind("<Button-1>", lambda e, h=hexc: self._pick_preset(h))
            self.swatches.append((cv, hexc, name))
        self.custom_sw = tk.Canvas(sw, width=28, height=28, bg=T["card"], highlightthickness=0,
                                   cursor="hand2")
        self.custom_sw.grid(row=0, column=len(T["presets"]), padx=(4, 0))
        self.custom_sw.bind("<Button-1>", lambda e: self._pick_custom())
        self.colour_note = self._label(c, "", 3, col=1, columnspan=2)
        self.colour_note.config(wraplength=self.W - 130, justify="left")
        cf = tk.Frame(c, bg=T["card"])
        cf.grid(row=4, column=1, columnspan=2, sticky="w", pady=(2, 4))
        self.rainbow_chk = self._check(cf, "Rainbow colours", self.rainbow,
                                       lambda: self._colour_style_changed("rainbow"))
        self.rainbow_chk.pack(side="left")
        self.xmas_chk = self._check(cf, "Christmas colours (red, green, white)",
                                    self.xmas_colours, lambda: self._colour_style_changed("xmas"))
        self.xmas_chk.pack(side="left", padx=(14, 0))

        self._label(c, "Brightness", 5)
        self.bright_s = self._scale(c, self.bright, BRIGHT_RANGE)
        self.bright_s.grid(row=5, column=1, columnspan=2, sticky="w")
        self._label(c, "Speed", 6)
        self.speed_s = self._scale(c, self.speed, SPEED_RANGE)
        self.speed_s.grid(row=6, column=1, columnspan=2, sticky="w")

        self._label(c, "Direction", 7, pady=(6, 0))
        df = tk.Frame(c, bg=T["card"])
        df.grid(row=7, column=1, columnspan=2, sticky="w", pady=(6, 0))
        self.dir_btns = []
        for v in range(DIR_RANGE[1] + 1):
            b = tk.Radiobutton(df, text=str(v + 1), variable=self.direction, value=v,
                               indicatoron=0, width=4, bg=T["trough"], fg=T["fg"],
                               selectcolor=T["accent"], activebackground=T["border"],
                               activeforeground=T["fg"], relief="flat", bd=0,
                               highlightthickness=0, font=("Segoe UI", 9), cursor="hand2",
                               pady=3)
            b.grid(row=0, column=v, padx=(0, 4))
            self.dir_btns.append(b)

        self.preview = tk.Canvas(c, width=self.W - 60, height=96, bg=T["card"],
                                 highlightthickness=0)
        self.preview.grid(row=8, column=0, columnspan=3, pady=(12, 8))
        self.apply_btn = self._button(c, "Apply lighting", self._apply, primary=True)
        self.apply_btn.grid(row=9, column=0, columnspan=3, sticky="ew")

        # ---- clock card
        k = self._card(right, "Screen clock", 0, padx=(6, 14))
        self.clock_lbl = tk.Label(k, text="", bg=T["card"], fg=T["fg"],
                                  font=("Segoe UI Light", 24))
        self.clock_lbl.grid(row=1, column=0, columnspan=2, sticky="w")
        self.date_lbl = self._label(k, "", 2, columnspan=2)
        self._button(k, "Sync clock now", self._sync_now).grid(row=1, column=2, rowspan=2,
                                                                 sticky="e")
        self._check(k, "Sync on start and every hour", self.auto_sync, self._save).grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(8, 0))
        tk.Label(k, textvariable=self.last_sync, bg=T["card"], fg=T["muted"],
                 font=("Segoe UI", 9)).grid(row=3, column=2, sticky="e", pady=(8, 0))
        self._check(k, "Also sync when Windows starts (runs in the background)",
                    self.autostart, self._toggle_autostart).grid(
            row=4, column=0, columnspan=3, sticky="w", pady=(4, 0))
        k.columnconfigure(1, weight=1)

        # ---- screen GIF card
        g = self._card(right, "Screen GIF", 1, padx=(6, 14))
        self.gif_cv = tk.Canvas(g, width=SCREEN_W * 2, height=SCREEN_H * 2, bg="#000000",
                                highlightthickness=1, highlightbackground=T["border"])
        self.gif_cv.grid(row=1, column=0, columnspan=3, pady=(0, 6))
        self.gif_info = self._label(g, "", 2, columnspan=3)
        self.gif_info.config(wraplength=self.W - 60, justify="left")
        of = tk.Frame(g, bg=T["card"])
        of.grid(row=3, column=0, columnspan=3, sticky="w", pady=(4, 0))
        self._check(of, "Fill the screen (crop edges)", self.gif_fill,
                    self._gif_reload).pack(side="left")
        tk.Label(of, text="Max frames", bg=T["card"], fg=T["fg"],
                 font=("Segoe UI", 10)).pack(side="left", padx=(14, 4))
        tk.Spinbox(of, from_=1, to=GIF_MAX_FRAMES, width=4, textvariable=self.gif_max,
                   bg=T["trough"], fg=T["fg"], buttonbackground=T["trough"],
                   insertbackground=T["fg"], relief="flat", font=("Segoe UI", 10),
                   highlightthickness=0, command=self._gif_reload).pack(side="left")
        bf = tk.Frame(g, bg=T["card"])
        bf.grid(row=4, column=0, columnspan=3, sticky="ew", pady=(8, 0))
        bf.columnconfigure(1, weight=1)
        self.gif_choose_btn = self._button(bf, "Choose GIF...", self._gif_choose)
        self.gif_choose_btn.grid(row=0, column=0, sticky="w")
        self.gif_upload_btn = self._button(bf, "Upload to keyboard", self._gif_upload,
                                           primary=True)
        self.gif_upload_btn.grid(row=0, column=1, sticky="ew", padx=(8, 0))
        self.gif_cancel_btn = self._button(bf, "Cancel upload", self._gif_cancel_click)
        self.gif_cancel_btn.grid(row=0, column=0, sticky="w")  # replaces "Choose" while busy
        self.gif_bar = tk.Canvas(g, width=10, height=8, bg=T["card"], highlightthickness=0)
        self.gif_bar.grid(row=5, column=0, columnspan=3, sticky="ew", pady=(8, 0))
        self._label(g, "Needs the USB cable, like the official driver. Over 2.4G the keyboard "
                    "doesn't change its GIF.", 6,
                    columnspan=3, pady=(6, 0)).config(wraplength=self.W - 60, justify="left")
        self._gif_refresh_ui()

        # ---- Christmas card
        x = self._card(left, "Christmas" if not self.xmas.get() else "❄  Christmas", 1,
                       padx=(14, 6))
        self._check(x, "Christmas theme (window + colour presets)", self.xmas,
                    self._toggle_theme).grid(row=1, column=0, columnspan=3, sticky="w")
        tw = tk.Frame(x, bg=T["card"])
        tw.grid(row=2, column=0, columnspan=3, sticky="w", pady=(6, 0))
        self._check(tw, "Twinkle: cycle red, green, gold, white every", self.twinkle,
                    self._toggle_twinkle).pack(side="left")
        tk.Spinbox(tw, from_=3, to=600, width=4, textvariable=self.twinkle_secs,
                   bg=T["trough"], fg=T["fg"], buttonbackground=T["trough"],
                   insertbackground=T["fg"], relief="flat", font=("Segoe UI", 10),
                   highlightthickness=0, command=self._save).pack(side="left", padx=4)
        tk.Label(tw, text="s", bg=T["card"], fg=T["fg"], font=("Segoe UI", 10)).pack(side="left")
        self._label(x, "Uses the effect, brightness and speed set above.", 3, columnspan=3,
                    pady=(2, 0))

        # ---- status bar
        tk.Label(root, textvariable=self.status, bg=T["bg"], fg=T["muted"], anchor="w",
                 wraplength=self.HW - 28, justify="left", font=("Segoe UI", 9)).grid(
            row=2, column=0, columnspan=2, sticky="ew", padx=16, pady=(0, 12))

        self._mode_changed(save=False)
        self._tick(reschedule=False)

    # ---------------------------------------------------------- lighting
    def _flags(self):
        return MODE_BY_NAME[self.mode.get().lower()][2]

    def _mode_changed(self, save=True):
        flags = self._flags()
        st = lambda f: "normal" if flags & f else "disabled"
        self.bright_s.config(state=st(F_BRIGHT))
        # Christmas colours uses Speed as its switching rate, even for effects without a speed
        speed_on = flags & F_SPEED or (self.xmas_colours.get() and self.mode.get() != "LED Off")
        self.speed_s.config(state="normal" if speed_on else "disabled")
        self.rainbow_chk.config(state=st(F_RAINBOW) if flags & F_PALETTE else "disabled")
        self.xmas_chk.config(state="disabled" if self.mode.get() == "LED Off" else "normal")
        ndir = 4 if flags & F_DIR4 else 2 if flags & F_DIR else 0
        for v, b in enumerate(self.dir_btns):
            b.config(state="normal" if v < ndir else "disabled")
        if self.direction.get() >= max(ndir, 1):
            self.direction.set(0)
        if self.mode.get() == "LED Off":
            note = "Backlight off."
        elif self.xmas_colours.get():
            note = ("Switches red → green → white, no colours in between. Speed sets how "
                    "fast. Keep this window open (it can be minimised)."
                    + ("" if flags & F_PALETTE else " Uses Static for this effect."))
        elif not flags & F_PALETTE:
            note = "This effect uses its own colours."
        else:
            note = ""
        self.colour_note.config(text=note)
        if note:
            self.colour_note.grid()
        else:
            self.colour_note.grid_remove()
        self._draw_swatches()
        self._draw_preview()
        if save:
            self._save()

    def _colour_style_changed(self, which):
        """Rainbow and Christmas colours are alternatives to a single colour."""
        if which == "rainbow" and self.rainbow.get():
            self.xmas_colours.set(False)
        if which == "xmas" and self.xmas_colours.get():
            self.rainbow.set(False)
        self._mode_changed()  # redraws swatches / preview, updates the Speed slider, saves

    def _draw_swatches(self):
        T = self.T
        usable = (bool(self._flags() & F_PALETTE) and not self.rainbow.get()
                  and not self.xmas_colours.get())
        for cv, hexc, name in self.swatches:
            cv.delete("all")
            sel = usable and hexc.lower() == self.color.lower()
            if sel:
                cv.create_oval(1, 1, 27, 27, outline=T["fg"], width=2)
            cv.create_oval(5, 5, 23, 23, fill=hexc if usable else T["trough"],
                           outline=T["border"])
        cv = self.custom_sw
        cv.delete("all")
        custom = usable and self.color.lower() not in [h.lower() for _, h, _ in self.swatches]
        if custom:
            cv.create_oval(1, 1, 27, 27, outline=T["fg"], width=2)
            cv.create_oval(5, 5, 23, 23, fill=self.color, outline=T["border"])
        else:
            cv.create_oval(5, 5, 23, 23, fill=T["trough"], outline=T["border"])
            cv.create_text(14, 13, text="+", fill=T["fg"] if usable else T["muted"],
                           font=("Segoe UI", 12))

    def _pick_preset(self, hexc):
        if not self._flags() & F_PALETTE:
            return
        self.color = hexc
        self.rainbow.set(False)
        self.xmas_colours.set(False)
        self._draw_swatches()
        self._draw_preview()
        self._save()

    def _pick_custom(self):
        from tkinter import colorchooser
        if not self._flags() & F_PALETTE:
            return
        c = colorchooser.askcolor(color=self.color, parent=self.root, title="Keyboard colour")
        if c and c[1]:
            self._pick_preset(c[1])

    def _draw_preview(self):
        """Mini keyboard tinted like the backlight."""
        cv, T = self.preview, self.T
        cv.delete("all")
        w, h = int(cv["width"]), int(cv["height"])
        cv.create_rectangle(0, 0, w - 1, h - 1, fill=T["bg"], outline=T["border"])
        mode = self.mode.get()
        flags = self._flags()
        xmas = self.xmas_colours.get() and self.preview_color is None
        rainbow = ((self.rainbow.get() or not flags & F_PALETTE) and self.preview_color is None
                   and not xmas)
        base = _hex_rgb(self.preview_color or self.color)
        level = 0.35 + 0.65 * self.bright.get() / BRIGHT_RANGE[1] if flags & F_BRIGHT else 1.0
        cols, rows, pad = 15, 5, 8
        kw, kh = (w - 2 * pad) / cols, (h - 2 * pad) / rows
        for r in range(rows):
            for col in range(cols):
                if r == rows - 1 and 3 < col < 10:
                    if col != 4:
                        continue
                    x0, x1 = pad + 4 * kw, pad + 10 * kw  # space bar
                else:
                    x0, x1 = pad + col * kw, pad + (col + 1) * kw
                y0 = pad + r * kh
                if mode == "LED Off":
                    fill = T["trough"]
                else:
                    if xmas:  # red / green / white stripes, nothing in between
                        rgb = _hex_rgb(XMAS_COLOURS[(col // 2) % len(XMAS_COLOURS)])
                    elif rainbow:
                        rr, gg, bb = colorsys.hsv_to_rgb(col / cols, 1, 1)
                        rgb = (rr * 255, gg * 255, bb * 255)
                    else:
                        rgb = base
                    fill = "#%02x%02x%02x" % tuple(int(v * level) for v in rgb)
                cv.create_rectangle(x0 + 2, y0 + 2, x1 - 2, y0 + kh - 2, fill=fill,
                                    outline="")

    def _lighting_kwargs(self, hexc=None):
        name = self.mode.get()
        mid, _, flags = MODE_BY_NAME[name.lower()]
        if hexc is not None and not flags & F_PALETTE:
            mid, _, flags = MODE_BY_NAME["static"]  # twinkle needs an effect with a colour
        r, g, b = _hex_rgb(hexc or self.color)
        rainbow = False if hexc else (self.rainbow.get() or not flags & F_PALETTE)
        return dict(mode=mid, r=r, g=g, b=b, rainbow=rainbow, brightness=self.bright.get(),
                    speed=self.speed.get(), direction=self.direction.get())

    def _apply(self):
        self.twinkle.set(False)
        self._stop_cycle()
        self._save()
        name = self.mode.get()
        if self.xmas_colours.get() and name != "LED Off":
            # the keyboard's own rainbow can't be limited to 3 colours, so the app switches
            # the effect's colour red -> green -> white with hard cuts (no colours in between)
            self.status.set("Christmas colours on (red, green, white). Keep this window open - "
                            "it can be minimised.")
            self._start_cycle(XMAS_COLOURS, lambda: XMAS_SECS[self.speed.get()])
            return
        self.status.set("Applying %s..." % name)
        self._submit(set_lighting, lambda ok, v: self.status.set(
            "Lighting set to %s via %s." % (name, KIND_LABEL.get(v, v)) if ok else str(v)),
            **self._lighting_kwargs())

    # ---------------------------------------------------------- colour cycles
    def _toggle_twinkle(self, reapply=True):
        if self.twinkle.get():
            self.xmas_colours.set(False)  # one colour cycle at a time
            self._draw_swatches()
            self.status.set("Twinkle on.")

            def secs():
                try:
                    return max(3, int(self.twinkle_secs.get()))
                except (ValueError, self.tk.TclError):
                    return 10
            self._start_cycle(TWINKLE_COLOURS, secs)
        else:
            self._stop_cycle()
            if reapply:
                self.status.set("Twinkle off - restoring your lighting...")
                self._apply()

    def _start_cycle(self, colours, secs_fn):
        self._stop_cycle()
        self.cycle_colours, self.cycle_secs, self.twinkle_i = colours, secs_fn, 0
        self._cycle_step()

    def _stop_cycle(self):
        if self.twinkle_job:
            self.root.after_cancel(self.twinkle_job)
            self.twinkle_job = None
        self.cycle_colours = None
        self.preview_color = None
        self._draw_preview()

    def _cycle_step(self):
        if not self.cycle_colours:
            return
        hexc = self.cycle_colours[self.twinkle_i % len(self.cycle_colours)]
        self.twinkle_i += 1
        self.preview_color = hexc
        self._draw_preview()
        if self.jobs.empty():  # never queue up a backlog if the keyboard is slow / asleep
            self._submit(set_lighting, lambda ok, v: None if ok else self.status.set(str(v)),
                         **self._lighting_kwargs(hexc))
        self.twinkle_job = self.root.after(int(self.cycle_secs() * 1000), self._cycle_step)

    # ---------------------------------------------------------- screen GIF
    def _gif_choose(self):
        from tkinter import filedialog
        p = filedialog.askopenfilename(parent=self.root, title="Choose a GIF for the keyboard screen",
                                       filetypes=[("GIF pictures", "*.gif"), ("All files", "*.*")],
                                       initialdir=os.path.dirname(self.gif_path) or None)
        if p:
            self.gif_path = p
            self._save()
            self._gif_reload()

    def _gif_reload(self, quiet=False):
        """(Re)read the chosen GIF on a helper thread: decode, pick frames, scale to 160x96."""
        if not self.gif_path or self.gif_busy:
            return
        self._save()
        self.gif_loading += 1
        token, path = self.gif_loading, self.gif_path
        fill, limit = self.gif_fill.get(), self._int(self.gif_max, 60)
        if not quiet:
            self.status.set("Reading %s..." % os.path.basename(path))
        self._gif_refresh_ui()

        def work():
            try:
                res = (True, dict(load_gif_for_screen(path, fill, limit), path=path))
            except Exception as e:
                res = (False, e)
            self.results.put((lambda ok, v: self._gif_loaded(token, quiet, ok, v), res))
        threading.Thread(target=work, daemon=True).start()

    def _gif_loaded(self, token, quiet, ok, val):
        if token != self.gif_loading:
            return  # a newer load (other file / option) replaced this one
        self.gif_loading = 0
        if not ok:
            # keep the previous GIF (if any) so one bad file doesn't lose it
            self.gif_path = self.gif["path"] if self.gif else ""
            self._save()
            if not quiet:
                self.status.set("Couldn't read that GIF: %s" % val)
        else:
            self.gif = val
            self._gif_make_images()
            if not quiet:
                self.status.set("GIF ready - click \"Upload to keyboard\".")
        self._gif_refresh_ui()

    def _gif_make_images(self):
        """Preview frames at 2x (what the 160x96 screen will show)."""
        self.gif_imgs = []
        for rgb, _ in (self.gif or {}).get("frames", []):
            ppm = b"P6 %d %d 255\n" % (SCREEN_W, SCREEN_H) + rgb
            img = self.tk.PhotoImage(data=ppm, format="ppm")
            self.gif_imgs.append(img.zoom(2))
        self.gif_anim_i = 0
        self._gif_animate()

    def _gif_animate(self):
        if self.gif_anim_job:
            self.root.after_cancel(self.gif_anim_job)
            self.gif_anim_job = None
        if not self.gif_imgs or not self.gif_cv.winfo_exists():
            return
        i = self.gif_anim_i % len(self.gif_imgs)
        self.gif_cv.delete("all")
        self.gif_cv.create_image(1, 1, image=self.gif_imgs[i], anchor="nw")
        self.gif_anim_i = i + 1
        if len(self.gif_imgs) > 1:
            ms = self.gif["frames"][i][1]
            self.gif_anim_job = self.root.after(max(20, min(510, ms)), self._gif_animate)

    def _gif_target(self):
        """The window only uploads by USB cable: over 2.4G the keyboard confirmed every packet in
        testing but the screen didn't change (the official driver doesn't offer it either).
        The command line can still try 2.4G: --via dongle --gif FILE."""
        try:
            t = [k for k, _ in gif_targets("usb") if k == "usb"]
        except Exception:
            t = []
        return t[0] if t else None

    def _gif_refresh_ui(self):
        """Info line, buttons and progress bar for the current state."""
        if not hasattr(self, "gif_info") or not self.gif_info.winfo_exists():
            return
        T = self.T
        kind = self._gif_target()
        if self.gif_loading:
            info = "Reading the GIF..."
        elif not self.gif:
            info = "No GIF chosen. The screen is 160 x 96; bigger GIFs are scaled down."
        else:
            n, total = len(self.gif["frames"]), self.gif["total"]
            info = "%s - %d x %d, %s" % (os.path.basename(self.gif_path), self.gif["size"][0],
                                        self.gif["size"][1],
                                        "%d frame%s" % (n, "" if n == 1 else "s") if n == total
                                        else "%d of %d frames used" % (n, total))
            if kind:
                info += ". Upload takes about %s by cable." % _fmt_secs(gif_seconds(n, kind))
            else:
                info += ". Connect the keyboard with its USB cable to upload."
        self.gif_info.config(text=info)
        ready = bool(self.gif) and bool(kind) and not self.gif_busy and not self.gif_loading
        self.gif_upload_btn.config(state="normal" if ready else "disabled",
                                   bg=T["accent"] if ready else T["trough"])
        if self.gif_busy:
            self.gif_choose_btn.grid_remove()
            self.gif_cancel_btn.grid()
            self.gif_bar.grid()
        else:
            self.gif_cancel_btn.grid_remove()
            self.gif_choose_btn.grid()
            self.gif_bar.grid_remove()
        if self.gif_imgs and not self.gif_anim_job:
            self._gif_animate()  # after a theme rebuild

    def _gif_upload(self):
        from tkinter import messagebox
        if not self.gif or self.gif_busy:
            return
        kind = self._gif_target()
        if not kind:
            self.status.set("Connect the keyboard with its USB cable to change the GIF.")
            return
        # the cable upload follows the official driver but hasn't been tried on hardware yet
        if not messagebox.askyesno(
                "Upload GIF by cable?",
                "This sends the GIF the same way the official Havit driver does over the USB "
                "cable. It hasn't been tested on this keyboard yet. If the upload stops halfway, "
                "the screen may show a broken picture until a GIF is uploaded in full.\n\n"
                "Upload now?", parent=self.root):
            return
        blob = gif_blob(self.gif["frames"])
        # nothing else may talk to the keyboard meanwhile: pause colour cycles
        self.gif_resume = self.cycle_colours is not None
        self.twinkle.set(False)
        self._stop_cycle()
        self.gif_cancel_ev = threading.Event()
        self.gif_busy, self.gif_prog, self.gif_t0 = True, (0, 1), time.time()
        self._gif_refresh_ui()
        self.status.set("Uploading GIF via %s..." % KIND_LABEL.get(kind, kind))

        def progress(i, total):
            self.gif_prog = (i, total)
        self._submit(upload_gif, self._gif_done, blob=blob, progress=progress,
                     cancel=self.gif_cancel_ev)

    def _gif_cancel_click(self):
        if self.gif_cancel_ev:
            self.gif_cancel_ev.set()
            self.status.set("Cancelling...")

    def _gif_draw_progress(self):
        if not self.gif_bar.winfo_exists():
            return
        T, cv = self.T, self.gif_bar
        i, total = self.gif_prog
        frac = i / max(1, total)
        w = cv.winfo_width()
        cv.delete("all")
        cv.create_rectangle(0, 0, w, 8, fill=T["trough"], outline="")
        cv.create_rectangle(0, 0, int(w * frac), 8, fill=T["accent"], outline="")
        if i and not (self.gif_cancel_ev and self.gif_cancel_ev.is_set()):
            left = (time.time() - self.gif_t0) / i * (total - i)
            self.status.set("Uploading GIF: %d%% (packet %d of %d), about %s left."
                            % (frac * 100, i, total, _fmt_secs(left)))

    def _gif_done(self, ok, val):
        self.gif_busy = False
        self._gif_refresh_ui()
        if ok:
            msg = ("GIF uploaded via %s in %s. If the screen shows the clock, switch it to the "
                   "GIF page on the keyboard." % (KIND_LABEL.get(val, val),
                                                  _fmt_secs(time.time() - self.gif_t0)))
        else:
            msg = str(val)
        if self.gif_resume:
            self.gif_resume = False
            self._apply()  # resume Christmas colours
            msg += " Christmas colours are back on."
        self.status.set(msg)

    # ---------------------------------------------------------- clock
    def _sync_done(self, ok, val, reschedule=False):
        now = datetime.datetime.now().strftime("%H:%M")
        if ok:
            self.last_sync.set("Last sync %s" % now)
            self.status.set("Clock synced via %s." % KIND_LABEL.get(val, val))
        else:
            self.status.set(str(val))
        if reschedule:  # hourly; if the keyboard was asleep / off, retry every minute
            self.root.after((3600 if ok else 60) * 1000, self._auto_sync)

    def _sync_now(self):
        self.status.set("Syncing clock...")
        self._submit(sync_clock, self._sync_done)

    def _auto_sync(self):
        if self.auto_sync.get():
            self._submit(sync_clock, lambda ok, v: self._sync_done(ok, v, reschedule=True))
        else:
            self.root.after(60 * 1000, self._auto_sync)

    def _tick(self, reschedule=True):
        now = datetime.datetime.now()
        self.clock_lbl.config(text=now.strftime("%H:%M:%S"))
        self.date_lbl.config(text=now.strftime("%A %d %B %Y"))
        if reschedule:
            self.root.after(1000, self._tick)

    # ---------------------------------------------------------- connection + theme
    def _refresh_conn(self):
        try:
            kinds = [k for k, _ in available(self.via)]
        except Exception:
            kinds = []
        self.conn_ok = bool(kinds)
        self.conn.set("Found: %s" % ", ".join(KIND_LABEL[k] for k in kinds) if kinds
                      else "Keyboard not found - plug in the 2.4G receiver")
        self._show_conn()
        if not self.gif_busy:
            self._gif_refresh_ui()  # cable plugged in / out changes how the GIF is sent
        self.root.after(5000, self._refresh_conn)

    def _show_conn(self):
        T = self.T
        self.header.itemconfig(self.conn_text, text=self.conn.get())
        self.header.itemconfig(self.conn_dot, fill=T["ok"] if self.conn_ok else T["err"])

    def _toggle_autostart(self):
        try:
            set_autostart(self.autostart.get())
            self.status.set("The clock will sync when Windows starts." if self.autostart.get()
                            else "Removed from Windows startup.")
        except OSError as e:
            self.autostart.set(get_autostart())
            self.status.set("Couldn't change Windows startup: %s" % e)

    def _toggle_theme(self):
        self._save()
        self.build()

    def _start_snow(self):
        self.snow_gen += 1
        gen, cv = self.snow_gen, self.header
        flakes = []
        for _ in range(40):
            x, y, r = random.uniform(0, self.HW), random.uniform(0, 70), random.choice((1, 1.5, 2))
            fid = cv.create_oval(x - r, y - r, x + r, y + r, fill="#ffffff", outline="",
                                 tags="snow")
            flakes.append([fid, random.uniform(0.3, 1.0), random.uniform(-0.3, 0.3)])
        cv.tag_lower("snow")  # behind the title text

        def fall():
            if gen != self.snow_gen or not cv.winfo_exists():
                return
            for f in flakes:
                cv.move(f[0], f[2], f[1])
                x0, y0, x1, y1 = cv.coords(f[0])
                if y0 > 72 or x1 < -2 or x0 > self.HW + 2:
                    nx = random.uniform(0, self.HW)
                    cv.move(f[0], nx - x0, -y0 - 4)
            self.root.after(60, fall)
        fall()

    def run(self):
        self.root.mainloop()


def gui(via="auto"):
    App(via).run()


# --------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description="Havit KB884L RGB + clock control (2.4G and cable)")
    ap.add_argument("--sync", action="store_true", help="sync the screen clock and exit")
    ap.add_argument("--retry", action="store_true",
                    help="with --sync: keep retrying for up to 5 minutes (keyboard asleep / "
                         "receiver not ready yet, e.g. right after login)")
    ap.add_argument("--list", action="store_true", help="list keyboard / receiver HID interfaces")
    ap.add_argument("--dry-run", action="store_true", help="print packets, don't send")
    ap.add_argument("--via", choices=["auto", "dongle", "usb", "legacy"], default="auto",
                    help="connection to use (default: auto)")
    ap.add_argument("--verbose", "-v", action="store_true", help="print sent/received reports")
    ap.add_argument("--mode", help="set lighting mode by name (e.g. Static, Breath) and exit")
    ap.add_argument("--color", default="ff0000", help="hex colour RRGGBB for --mode (default ff0000)")
    ap.add_argument("--rainbow", action="store_true")
    ap.add_argument("--brightness", type=int, default=3, help="%d-%d (default 3)" % BRIGHT_RANGE)
    ap.add_argument("--speed", type=int, default=3, help="%d-%d (default 3)" % SPEED_RANGE)
    ap.add_argument("--direction", type=int, default=0)
    ap.add_argument("--gif", metavar="FILE", help="upload a GIF to the screen and exit")
    ap.add_argument("--fill", action="store_true", help="with --gif: fill the screen (crop)")
    ap.add_argument("--max-frames", type=int, default=GIF_MAX_FRAMES,
                    help="with --gif: use at most this many frames (default %d)" % GIF_MAX_FRAMES)
    a = ap.parse_args()

    try:
        if a.gif:
            g = load_gif_for_screen(a.gif, a.fill, a.max_frames)
            blob = gif_blob(g["frames"])
            targets = gif_targets(a.via)
            kind = targets[0][0] if targets else ("dongle" if a.via == "auto" else a.via)
            print("%s: %dx%d, %d of %d frames, %d bytes of screen data"
                  % (a.gif, g["size"][0], g["size"][1], len(g["frames"]), g["total"], len(blob)))
            if a.dry_run:
                pk = gif_packets_24g(blob) if kind == "dongle" else gif_packets_cable(blob)
                size = 33 if kind == "dongle" else GIF_CABLE_REPORT
                print("(dry run, %s - nothing is sent) %d packets of %d bytes, about %s"
                      % (KIND_LABEL.get(kind, kind), len(pk), size,
                         _fmt_secs(gif_seconds(len(g["frames"]), kind))))
                for i in sorted({0, 1, len(pk) - 2, len(pk) - 1}):
                    if 0 <= i < len(pk):
                        r = bytes([0]) + pk[i]
                        print("#%d: %s%s" % (i, _hex(r[:40]), " ..." if len(r) > 40 else ""))
            else:
                last = [0]

                def prog(i, n):
                    if i == n or time.time() - last[0] > 2:
                        last[0] = time.time()
                        print("  %d / %d packets" % (i, n), flush=True)
                kind = upload_gif(a.via, a.verbose, blob=blob, progress=prog)
                print("GIF uploaded via %s." % KIND_LABEL[kind])
        elif a.list:
            found = list_interfaces()
            for i in found:
                print("%04X:%04X usage_page=0x%04X usage=0x%04X in=%d out=%d feature=%d product=%r\n  %s"
                      % (i["vidpid"] + (i["usage_page"], i["usage"], i["in_len"], i["out_len"],
                                        i["feat_len"], i["product"], i["path"])))
            print("%d interface(s) found." % len(found))
            if sys.platform == "win32":
                usable = [k for k in AUTO_ORDER if _candidates(k, found)]
                print("Usable connections: %s" % (", ".join(usable) or "none"))
        elif a.sync:
            if a.dry_run:
                dry_run(a.via, "clock")
            else:
                deadline = time.time() + (300 if a.retry else 0)
                while True:
                    try:
                        kind = sync_clock(a.via, a.verbose)
                        break
                    except (KeyboardNotFound, IOError):
                        if time.time() >= deadline:
                            raise
                        time.sleep(15)
                print("Clock synced via %s." % KIND_LABEL[kind])
        elif a.mode:
            if a.mode.lower() not in MODE_BY_NAME:
                sys.exit("Unknown mode %r. Modes: %s" % (a.mode, ", ".join(m[1] for m in MODES)))
            mid, name, flags = MODE_BY_NAME[a.mode.lower()]
            r, g, b = (int(a.color[i:i + 2], 16) for i in (0, 2, 4))
            kw = dict(mode=mid, r=r, g=g, b=b, rainbow=a.rainbow or not flags & F_PALETTE,
                      brightness=a.brightness, speed=a.speed, direction=a.direction)
            if a.dry_run:
                dry_run(a.via, "lighting", **kw)
            else:
                kind = set_lighting(a.via, a.verbose, **kw)
                print("Lighting set to %s via %s." % (name, KIND_LABEL[kind]))
        else:
            gui(a.via)
    except (KeyboardNotFound, IOError, ValueError, GifCancelled) as e:
        print(e)
        sys.exit(1)


if __name__ == "__main__":
    main()
