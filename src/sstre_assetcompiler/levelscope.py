# SPDX-FileCopyrightText: 2026 Handelsonderneming S.D. Broekhoven, trading as ITEagle Europe
# SPDX-License-Identifier: GPL-3.0-only
"""Per-level asset scope: which Classic textures a level's world file names.

Black-box observation of the owner's local ``.wld`` files (SSTRE EXP-019),
no engine source: a world file contains ``DICT`` chunks of the form::

    "DICT" int32 count, count x { "DFNM" int32 len, char[len] }   "DEND"

(the same ``DFNM`` record as in ``.tex`` files). The names are resource
paths (textures, models, entity classes, sounds). This module collects the
``.tex`` names of every complete ``DICT`` chunk.

Limits [ASM]: textures that entity classes load by name from their code
(e.g. some effects, HUD) are not in the world dictionary and so not in the
scope; textures named inside models are not followed.

The scope document is also an asset-facts file for ``sstre-ac plan
--assets``: each entry carries the decoded header facts (pixel size,
firstMip, alpha mode, frames, file hash) and a path-based fallback
category, used only for assets without a source-selection record.
"""

from __future__ import annotations

import hashlib
import struct
import zipfile
from pathlib import Path, PurePosixPath

from . import GENERATOR_NAME, __version__
from . import classic_tex as ct
from .inventory import normalized_id_path
from .jcs import content_hash

SCOPE_FORMAT_VERSION = "0.1.0"
MAX_DICT = 1 << 16
MAX_NAME = 1 << 12

# path prefix (normalized, lower case) -> fallback category; first match wins
CATEGORY_RULES = (
    ("fonts/", "font"),
    ("textures/interface/", "ui"), ("textures/computer/", "ui"), ("textures/menu/", "ui"),
    ("textures/logo", "ui"), ("data/", "ui"),
    ("textures/background/", "sky"),
    ("textures/detail/", "detail"), ("models/bumptextures/", "detail"),
    ("models/speculartextures/", "technical"), ("models/reflectiontextures/", "technical"),
    ("models/editor/", "technical"), ("textures/editor/", "technical"),
    ("models/effects/", "effects"), ("textures/effects/", "effects"), ("modelsmp/effects/", "effects"),
    ("models/enemies/", "enemy"), ("modelsmp/enemies/", "enemy"),
    ("models/player/", "player"), ("modelsmp/player/", "player"),
    ("models/weapons/", "weapon"), ("modelsmp/weapons/", "weapon"),
    ("models/items/", "items"), ("modelsmp/items/", "items"),
    ("models/plants/", "vegetation"), ("modelsmp/plants/", "vegetation"),
    ("models/", "props"), ("modelsmp/", "props"),
    ("textures/general/grass", "terrain"), ("textures/general/sand", "terrain"),
    ("textures/levels/", "architecture"), ("texturesmp/levels/", "architecture"),
    ("textures/general/", "architecture"), ("texturesmp/general/", "architecture"),
)


class ScopeError(ValueError):
    pass


def fallback_category(asset_path: str) -> str:
    p = asset_path.casefold()
    for prefix, cat in CATEGORY_RULES:
        if p.startswith(prefix):
            return cat
    return "other"


def world_dictionary(data: bytes) -> list[str]:
    """All names of every complete DICT ... DEND chunk, in file order."""
    names: list[str] = []
    pos = 0
    while True:
        i = data.find(b"DICT", pos)
        if i < 0:
            return names
        pos = i + 4
        if i + 8 > len(data):
            continue
        (n,) = struct.unpack_from("<i", data, i + 4)
        if not 0 <= n <= MAX_DICT:
            continue
        o, chunk = i + 8, []
        for _ in range(n):
            if data[o:o + 4] != b"DFNM" or o + 8 > len(data):
                chunk = None
                break
            (ln,) = struct.unpack_from("<i", data, o + 4)
            if not 0 <= ln <= MAX_NAME or o + 8 + ln > len(data):
                chunk = None
                break
            chunk.append(data[o + 8:o + 8 + ln].decode("latin-1"))
            o += 8 + ln
        if chunk is not None and data[o:o + 4] == b"DEND":
            names.extend(chunk)
            pos = o + 4


def _read(root: Path, idx: dict, vpath: str) -> tuple[bytes, str]:
    loose = root / Path(*PurePosixPath(vpath.replace("\\", "/")).parts)
    if loose.is_file():
        return loose.read_bytes(), "loose"
    hit = idx.get(vpath.replace("\\", "/").casefold())
    if hit is None:
        raise ScopeError(f"{vpath} not found in the install")
    with zipfile.ZipFile(hit[0]) as zf:
        return zf.read(hit[1]), "archive"


def level_scope(root: Path, edition: str, levels: list[str]) -> dict:
    """Scope document for the given levels (virtual paths) of one install.
    Textures are read from the archives (the packager's source); a loose
    copy in the game root is reported, not used."""
    from .texextract import archive_index
    root = Path(root)
    idx = archive_index(root)
    lv_out = []
    found: dict[str, dict] = {}
    missing = set()
    for lv in levels:
        data, where = _read(root, idx, lv)
        names = world_dictionary(data)
        if not names:
            raise ScopeError(f"{lv}: no world dictionary found")
        texs = sorted({n.replace("\\", "/") for n in names if n.casefold().endswith(".tex")},
                      key=str.casefold)
        lv_out.append({"level": lv.replace("\\", "/"), "sha256": "sha256:" + hashlib.sha256(data).hexdigest(),
                       "source": where, "dictionaryNames": len(names), "textures": len(texs)})
        for t in texs:
            aid = f"{edition}:{normalized_id_path(t)}"
            if aid in found:
                found[aid]["levels"].append(lv.replace("\\", "/"))
                continue
            hit = idx.get(t.casefold())
            if hit is None:
                missing.add(aid)
                continue
            with zipfile.ZipFile(hit[0]) as zf:
                raw = zf.read(hit[1])
            try:
                tex = ct.decode(raw)
            except ct.TexCodecError:
                missing.add(aid)
                continue
            rel = aid.split(":", 1)[1]
            f = {"asset_id": aid, "category": fallback_category(rel), "categorySource": "path-rule",
                 "width_px": tex.width, "height_px": tex.height, "first_mip": tex.first_mip,
                 "alpha_mode": tex.alpha_mode(), "frames": tex.frame_count,
                 "source_sha256": hashlib.sha256(raw).hexdigest(), "levels": [lv.replace("\\", "/")]}
            if (root / Path(*PurePosixPath(t).parts)).is_file():
                f["looseCopyInRoot"] = True
            found[aid] = f
    assets = [found[k] for k in sorted(found)]
    body = {"edition": edition, "levels": lv_out, "assets": assets, "missing": sorted(missing)}
    return {"scopeFormatVersion": SCOPE_FORMAT_VERSION, "kind": "sstre-asset-scope",
            "generator": {"name": GENERATOR_NAME, "version": __version__}, **body,
            "scopeHash": content_hash(body), "localOnly": True}
