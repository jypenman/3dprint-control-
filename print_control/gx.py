"""Read and write FlashForge ".gx" files (FlashPrint's "xgcode" format).

A .gx file is a small binary header, an 80x60 BMP thumbnail, then ordinary
G-code text.  The layout below is the community's reverse-engineered one; it
is NOT confirmed against one of Josh's own files yet.  `read_gx` checks that
the offsets are self-consistent and raises if they are not, so a wrong guess
fails loudly instead of silently producing garbage.

Header (little-endian), 58 bytes:

    0   12s  magic "xgcode 1.0\\n\\0"
    12  4x   padding
    16  u32  bitmap_start   (58)
    20  u32  gcode_start    (58 + bitmap size)
    24  u32  gcode_start    (repeated)
    28  u32  print time, seconds
    32  u32  filament used, right extruder, mm
    36  u32  filament used, left extruder, mm
    40  u16  multi-extruder type
    42  u16  layer height, microns
    44  u16  (unknown)
    46  u16  perimeter shells
    48  u16  print speed, mm/s
    50  u16  platform temperature, C
    52  u16  right extruder temperature, C
    54  u16  left extruder temperature, C
    56  u16  (unknown)
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Optional

MAGIC = b"xgcode 1.0\n\x00"
HEADER_FMT = "<12s4xIIIIIIHHHHHHHHH"
HEADER_SIZE = struct.calcsize(HEADER_FMT)  # 58
THUMB_W, THUMB_H = 80, 60


@dataclass
class GxInfo:
    print_seconds: int = 0
    filament_mm: int = 0
    filament_left_mm: int = 0
    multi_extruder: int = 11
    layer_height_um: int = 200
    unknown1: int = 0
    shells: int = 2
    speed: int = 60
    bed_temp: int = 50
    nozzle_temp: int = 210
    nozzle_temp_left: int = 0
    unknown2: int = 0


@dataclass
class GxFile:
    info: GxInfo
    bitmap: bytes
    gcode: bytes
    gcode_start: int = field(default=0)

    @property
    def gcode_text(self) -> str:
        return self.gcode.decode("utf-8", errors="replace")


def is_gx(data: bytes) -> bool:
    return data[:12] == MAGIC


def read_gx(data: bytes) -> GxFile:
    if not is_gx(data):
        raise ValueError("not a .gx file (magic bytes do not match)")
    if len(data) < HEADER_SIZE:
        raise ValueError("file shorter than a .gx header")
    (magic, bmp_start, gstart, gstart2, secs, fil_r, fil_l, multi, lh, u1,
     shells, speed, bed, noz_r, noz_l, u2) = struct.unpack_from(HEADER_FMT, data)
    if bmp_start != HEADER_SIZE or not (bmp_start < gstart <= len(data)) or gstart != gstart2:
        raise ValueError(
            f".gx header offsets look wrong (bitmap {bmp_start}, gcode {gstart}/{gstart2}, "
            f"size {len(data)}); the assumed layout may not match this file")
    info = GxInfo(secs, fil_r, fil_l, multi, lh, u1, shells, speed, bed, noz_r, noz_l, u2)
    return GxFile(info, data[bmp_start:gstart], data[gstart:], gstart)


def blank_bitmap(rgb=(40, 40, 40)) -> bytes:
    """A plain 80x60 24-bit BMP, used when no thumbnail is supplied."""
    row = bytes(rgb[::-1]) * THUMB_W  # BMP stores BGR
    pad = (4 - len(row) % 4) % 4
    pixels = (row + b"\x00" * pad) * THUMB_H
    return _bmp_wrap(pixels)


def bitmap_from_image(img) -> bytes:
    """Make the 80x60 thumbnail from a PIL image."""
    img = img.convert("RGB").resize((THUMB_W, THUMB_H))
    rows = []
    for y in range(THUMB_H - 1, -1, -1):  # BMP rows go bottom-up
        row = bytearray()
        for x in range(THUMB_W):
            r, g, b = img.getpixel((x, y))
            row += bytes((b, g, r))
        row += b"\x00" * ((4 - len(row) % 4) % 4)
        rows.append(bytes(row))
    return _bmp_wrap(b"".join(rows))


def _bmp_wrap(pixels: bytes) -> bytes:
    file_size = 14 + 40 + len(pixels)
    file_hdr = struct.pack("<2sIHHI", b"BM", file_size, 0, 0, 54)
    info_hdr = struct.pack("<IiiHHIIiiII", 40, THUMB_W, THUMB_H, 1, 24, 0,
                           len(pixels), 2835, 2835, 0, 0)
    return file_hdr + info_hdr + pixels


def write_gx(gcode: bytes, info: Optional[GxInfo] = None, bitmap: Optional[bytes] = None) -> bytes:
    info = info or GxInfo()
    bitmap = bitmap if bitmap is not None else blank_bitmap()
    gstart = HEADER_SIZE + len(bitmap)
    header = struct.pack(
        HEADER_FMT, MAGIC, HEADER_SIZE, gstart, gstart,
        int(info.print_seconds), int(info.filament_mm), int(info.filament_left_mm),
        info.multi_extruder, info.layer_height_um, info.unknown1, info.shells,
        info.speed, info.bed_temp, info.nozzle_temp, info.nozzle_temp_left, info.unknown2)
    return header + bitmap + gcode


def load_any(data: bytes):
    """Return (gcode_text, gcode_start_offset, GxFile-or-None) for .gx or plain G-code."""
    if is_gx(data):
        gx = read_gx(data)
        return gx.gcode_text, gx.gcode_start, gx
    return data.decode("utf-8", errors="replace"), 0, None
