# SPDX-FileCopyrightText: 2026 Handelsonderneming S.D. Broekhoven, trading as ITEagle Europe
# SPDX-License-Identifier: GPL-3.0-only
"""Minimal KTX 2.0 writer and header reader (uncompressed RGBA8, 2D).

Written from the Khronos *KTX File Format Specification* 2.0 (sections
"File Structure", "Level Index", "Data Format Descriptor", "Key/Value Data")
and the Khronos *Data Format Specification* basic descriptor block. No code
from KTX-Software or any other implementation was used. Only what the SSTRE
packager needs is supported: one 2D image, no layers or faces, no
supercompression, a full mip chain, ``VK_FORMAT_R8G8B8A8_UNORM``.

``read_header`` parses the fixed header and level index of any KTX2 file,
e.g. one written by an external BCn encoder, so that the packager can check
and record what it ships.
"""

from __future__ import annotations

import struct

import numpy as np

IDENTIFIER = b"\xabKTX 20\xbb\r\n\x1a\n"
VK_FORMAT_R8G8B8A8_UNORM = 37
VK_FORMAT_NAMES = {37: "rgba8", 43: "rgba8-srgb", 131: "bc1", 132: "bc1-srgb", 133: "bc1a",
                   137: "bc3", 139: "bc4", 140: "bc4-snorm", 141: "bc5", 142: "bc5-snorm",
                   145: "bc7", 146: "bc7-srgb"}
_HEADER = struct.Struct("<12s9I")      # identifier + 9 uint32 fields
_INDEX = struct.Struct("<4I2Q")         # dfd off/len, kvd off/len, sgd off/len


class Ktx2Error(ValueError):
    pass


def mip_chain(rgba: np.ndarray) -> list[np.ndarray]:
    """Full chain down to 1x1 with a 2x2 box filter (odd sides: the last
    row/column is dropped before averaging; a side of 1 is kept)."""
    levels = [np.ascontiguousarray(rgba, dtype=np.uint8)]
    while levels[-1].shape[0] > 1 or levels[-1].shape[1] > 1:
        a = levels[-1].astype(np.uint32)
        h, w = a.shape[:2]
        if h > 1:
            a = a[0:h - h % 2:2] + a[1:h:2]
            a = (a + 1) // 2
        if w > 1:
            a = a[:, 0:w - w % 2:2] + a[:, 1:w:2]
            a = (a + 1) // 2
        levels.append(a.astype(np.uint8))
    return levels


def _dfd_rgba8_unorm() -> bytes:
    samples = b"".join(
        struct.pack("<HBB4BII", ch * 8, 7, cid, 0, 0, 0, 0, 0, 255)
        for ch, cid in ((0, 0), (1, 1), (2, 2), (3, 15)))
    block_size = 24 + len(samples)
    block = struct.pack("<IHH", 0, 2, block_size)       # vendor 0 / type 0, version 2
    block += bytes([1, 1, 1, 0])                        # RGBSDA, BT.709, linear, straight alpha
    block += bytes([0, 0, 0, 0])                        # texel block 1x1x1x1
    block += bytes([4, 0, 0, 0, 0, 0, 0, 0])            # bytesPlane0 = 4
    block += samples
    return struct.pack("<I", 4 + len(block)) + block


def _kvd(pairs: list[tuple[str, str]]) -> bytes:
    out = b""
    for k, v in sorted(pairs):
        kv = k.encode("utf-8") + b"\0" + v.encode("utf-8") + b"\0"
        entry = struct.pack("<I", len(kv)) + kv
        out += entry + b"\0" * (-len(entry) % 4)
    return out


def write_rgba8(rgba: np.ndarray, *, writer: str, mips: bool = True) -> bytes:
    """Encode an ``(H, W, 4)`` uint8 image as KTX2 R8G8B8A8_UNORM."""
    if rgba.dtype != np.uint8 or rgba.ndim != 3 or rgba.shape[2] != 4:
        raise Ktx2Error("expected an (H, W, 4) uint8 image")
    h, w = rgba.shape[:2]
    levels = mip_chain(rgba) if mips else [np.ascontiguousarray(rgba)]
    n = len(levels)
    dfd = _dfd_rgba8_unorm()
    kvd = _kvd([("KTXwriter", writer)])
    off = _HEADER.size + _INDEX.size + 24 * n
    dfd_off = off
    off += len(dfd)
    kvd_off = off
    off += len(kvd)
    # levels in the file: smallest first, each aligned to lcm(4, 4) = 4
    data = bytearray()
    placed = [None] * n
    cur = off
    for i in reversed(range(n)):
        pad = -cur % 4
        data += b"\0" * pad
        cur += pad
        raw = levels[i].tobytes()
        placed[i] = (cur, len(raw))
        data += raw
        cur += len(raw)
    head = _HEADER.pack(IDENTIFIER, VK_FORMAT_R8G8B8A8_UNORM, 1, w, h, 0, 0, 1, n, 0)
    index = _INDEX.pack(dfd_off, len(dfd), kvd_off, len(kvd), 0, 0)
    lvl = b"".join(struct.pack("<3Q", o, ln, ln) for o, ln in placed)
    return head + index + lvl + dfd + kvd + bytes(data)


def read_header(data: bytes) -> dict:
    """Fixed header and level index of a KTX2 file (no payload decoding)."""
    if len(data) < _HEADER.size + _INDEX.size or data[:12] != IDENTIFIER:
        raise Ktx2Error("not a KTX2 file")
    _, vkf, tsz, w, h, d, layers, faces, nlev, scheme = _HEADER.unpack_from(data, 0)
    nl = max(1, nlev)
    end = _HEADER.size + _INDEX.size + 24 * nl
    if len(data) < end:
        raise Ktx2Error("truncated level index")
    levels = []
    for i in range(nl):
        o, ln, uln = struct.unpack_from("<3Q", data, _HEADER.size + _INDEX.size + 24 * i)
        if o + ln > len(data):
            raise Ktx2Error("level outside the file")
        levels.append({"byteOffset": o, "byteLength": ln, "uncompressedByteLength": uln})
    return {"vkFormat": vkf, "format": VK_FORMAT_NAMES.get(vkf, f"vk{vkf}"), "typeSize": tsz,
            "width": w, "height": h, "depth": d, "layers": layers, "faces": faces,
            "levelCount": nlev, "supercompression": scheme, "levels": levels}
