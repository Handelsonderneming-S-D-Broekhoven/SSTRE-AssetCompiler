# SPDX-FileCopyrightText: 2026 Handelsonderneming S.D. Broekhoven, trading as ITEagle Europe
# SPDX-License-Identifier: GPL-3.0-only
"""Runtime overlay packager: resolved build plan + available inputs ->
a directory that is copied over a game root (``sstre-ac package``).

Inputs (all local, read-only):

* the build manifest written by ``sstre-ac plan`` (its ``planHash`` is
  re-checked, so an edited plan is refused);
* the Classic install(s), ``EDITION=ROOT`` (``.gro`` archives; the original
  ``.tex`` of every packaged asset is read from there and must match the
  hash the plan recorded);
* image directories of HD sources: ``<name>.json`` sidecars with
  ``edition``, ``key``, ``source_sha256``, ``image`` and optional
  ``companion_maps`` (the documented source-selection image interface,
  ``docs/source-selection.md``);
* asset-pack directories (``pack.json`` + files) for layers 6 and 7.

Output layout (relative to the game root)::

    <virtual path>.tex                                   raster replacement
    OverridenTextures/Compressed/<path>{,_n,_rme}.ktx2   ray-tracing override
    Scripts/SSTRE/TextureProfile.ini                     engine settings
    SSTRE/package-manifest.json                          provenance (local only)

Only assets whose albedo is not the Classic original, or that gain
material maps, are written; everything else stays in the game archives.
Raster ``.tex`` keep the Classic logical size (mex) and set ``TEX_32BIT``
by default. RT overrides follow the ``OverridenTextures`` layout observed in
EXP-002/EXP-009: albedo, ``_n`` (tangent-space normal, X/Y/Z in R/G/B) and
``_rme`` (R roughness, G metallic, B emission). Gloss becomes
roughness = 1 - gloss with metallic and emission 0 [ASM: conversion choice].

The packager is deterministic: the same plan, inputs and options give
byte-identical files and the same ``packageHash``. No absolute paths and no
timestamps are recorded. The output references proprietary assets: keep it
local (GATE-05).
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
from pathlib import Path, PurePosixPath

import numpy as np

from . import GENERATOR_NAME, __version__
from . import classic_tex as ct
from . import ktx2
from . import platform_profiles as plat
from .inventory import normalized_id_path
from .jcs import content_hash, dumps_pretty

PACKAGE_FORMAT_VERSION = "0.1.0"
MANIFEST_PATH = "SSTRE/package-manifest.json"
RT_ROOT = "OverridenTextures/Compressed"
RT_SUFFIX = {"albedo": "", "normal": "_n", "gloss": "_rme"}
CMP_FORMATS = {"bc1": "BC1", "bc3": "BC3", "bc4": "BC4", "bc5": "BC5", "bc7": "BC7"}
VK_EXPECT = {"bc1": {131, 133}, "bc3": {137}, "bc4": {139}, "bc5": {141}, "bc7": {145}, "rgba8": {37}}
TARGETS = ("raster", "rt")


class PackageError(ValueError):
    pass


def _sha(x: str | None) -> str | None:
    if not x:
        return None
    return x if x.startswith("sha256:") else "sha256:" + x.lower()


def _bytes_sha(b: bytes) -> str:
    return "sha256:" + hashlib.sha256(b).hexdigest()


# ------------------------------------------------------------- images ----

def _pil():
    from PIL import Image
    return Image


def _load_png(path: Path) -> np.ndarray:
    with _pil().open(path) as im:
        return np.asarray(im.convert("RGBA")).copy()


def _png_bytes(a: np.ndarray) -> bytes:
    import io
    buf = io.BytesIO()
    _pil().fromarray(a, "RGBA").save(buf, format="PNG")
    return buf.getvalue()


def resize(a: np.ndarray, w: int, h: int) -> np.ndarray:
    """Lanczos (Pillow) resize of an RGBA image; no-op at the same size."""
    if a.shape[1] == w and a.shape[0] == h:
        return a
    im = _pil().fromarray(a, "RGBA").resize((w, h), _pil().Resampling.LANCZOS)
    return np.asarray(im).copy()


def normal_layout(a: np.ndarray) -> str:
    """``ag`` when X is stored in alpha and Y in green with R == B (the
    two-channel layout seen in HD normal-map exports), else ``rgb``."""
    rb_equal = float(np.mean(a[..., 0] == a[..., 2]))
    if rb_equal >= 0.95 and int(a[..., 3].max()) - int(a[..., 3].min()) > 16:
        return "ag"
    return "rgb"


def normal_to_rgb(a: np.ndarray, layout: str) -> np.ndarray:
    """Tangent-space normal as R=X, G=Y, B=Z (unit length), A=255."""
    if layout == "ag":
        x = a[..., 3].astype(np.float64) / 127.5 - 1.0
        y = a[..., 1].astype(np.float64) / 127.5 - 1.0
        z = np.sqrt(np.clip(1.0 - x * x - y * y, 0.0, 1.0))
    else:
        x, y, z = (a[..., i].astype(np.float64) / 127.5 - 1.0 for i in range(3))
    n = np.sqrt(x * x + y * y + z * z)
    n[n == 0] = 1.0
    out = np.empty(a.shape[:2] + (4,), np.uint8)
    for i, c in enumerate((x / n, y / n, z / n)):
        out[..., i] = np.clip(np.rint((c + 1.0) * 127.5), 0, 255).astype(np.uint8)
    out[..., 3] = 255
    return out


def renormalize(a: np.ndarray) -> np.ndarray:
    return normal_to_rgb(a, "rgb")


def gloss_to_rme(a: np.ndarray) -> np.ndarray:
    """``_rme`` from a gloss map: R = 255 - gloss (green channel), G = B = 0."""
    out = np.zeros(a.shape[:2] + (4,), np.uint8)
    out[..., 0] = 255 - a[..., 1]
    out[..., 3] = 255
    return out


def density_fit(classic_px: tuple[int, int], first_mip: int, want: tuple[int, int]) -> tuple[int, int]:
    """Largest size classic_px * 2^k (0 <= k <= first_mip) within ``want``;
    the raster path keeps mex, so only these sizes are possible."""
    cw, ch = classic_px
    k = 0
    while k < first_mip and cw << (k + 1) <= want[0] and ch << (k + 1) <= want[1]:
        k += 1
    return cw << k, ch << k


# ------------------------------------------------------------ encoders ----

class Encoder:
    """KTX2 encoding: built-in RGBA8, or BCn through an external
    ``compressonatorcli`` (as in EXP-002/EXP-013) when one is given."""

    def __init__(self, bc_encoder: Path | None):
        self.exe = Path(bc_encoder) if bc_encoder else None
        self.info = {"builtin": {"name": "sstre-assetcompiler-ktx2", "formats": ["rgba8"]}}
        if self.exe:
            if not self.exe.is_file():
                raise PackageError(f"BC encoder not found: {self.exe}")
            self.info["bc"] = {"name": self.exe.name, "sha256": _bytes_sha(self.exe.read_bytes()),
                               "args": "-fd <FMT> -miplevels 20 <in.png> <out.ktx2>"}

    def encode(self, a: np.ndarray, fmt: str, tmp: Path) -> tuple[bytes, str, list[str]]:
        steps = []
        if fmt != "rgba8" and (self.exe is None or fmt not in CMP_FORMATS):
            steps.append(f"format-fallback:{fmt}->rgba8")
            fmt = "rgba8"
        if fmt == "rgba8":
            data = ktx2.write_rgba8(a, writer=f"{GENERATOR_NAME} {__version__}")
            steps.append("mips:box:full-chain")
        else:
            src, dst = tmp / "in.png", tmp / "out.ktx2"
            for p in (src, dst):
                if p.exists():
                    p.unlink()
            src.write_bytes(_png_bytes(a))
            r = subprocess.run([str(self.exe), "-fd", CMP_FORMATS[fmt], "-miplevels", "20",
                                str(src), str(dst)], capture_output=True, text=True,
                               stdin=subprocess.DEVNULL)
            if r.returncode != 0 or not dst.is_file():
                raise PackageError(f"BC encoder failed ({r.returncode}): {r.stdout[-300:]} {r.stderr[-300:]}")
            data = dst.read_bytes()
            steps.append(f"encode:{self.exe.name}:{CMP_FORMATS[fmt]}:miplevels20")
        hdr = ktx2.read_header(data)
        if hdr["vkFormat"] not in VK_EXPECT[fmt] or (hdr["width"], hdr["height"]) != (a.shape[1], a.shape[0]):
            raise PackageError(f"encoder produced vkFormat {hdr['vkFormat']} {hdr['width']}x{hdr['height']}"
                               f", expected {fmt} {a.shape[1]}x{a.shape[0]}")
        return data, fmt, steps


# -------------------------------------------------------------- inputs ----

def classic_index(roots: dict[str, Path]) -> dict[str, tuple[Path, str]]:
    """assetId -> (archive, entry name) over the given editions."""
    from .texextract import archive_index
    out = {}
    for edition in sorted(roots):
        for _, (arch, name) in sorted(archive_index(Path(roots[edition])).items()):
            if name.casefold().endswith(".tex"):
                out[f"{edition}:{normalized_id_path(name)}"] = (arch, name)
    return out


def hd_index(dirs: list[Path]) -> dict[str, tuple[Path, dict]]:
    out = {}
    for d in dirs:
        for f in sorted(Path(d).glob("*.json")):
            try:
                doc = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(doc, dict) and doc.get("edition") and doc.get("key") and doc.get("image"):
                out.setdefault(f"{doc['edition']}:{doc['key']}", (Path(d), doc))
    return out


def pack_index(dirs: list[Path]) -> dict[tuple[str, str], tuple[Path, dict]]:
    from .layers import pack_hash
    out = {}
    for d in dirs:
        p = Path(d) / "pack.json"
        doc = json.loads(p.read_text(encoding="utf-8"))
        out[(doc["packId"], doc["version"])] = (Path(d), dict(doc, _hash=pack_hash(doc)))
    return out


def _read_member(arch: Path, name: str) -> bytes:
    import zipfile
    with zipfile.ZipFile(arch) as zf:
        return zf.read(name)


# ------------------------------------------------------------- package ----

def check_plan(manifest: dict) -> None:
    if manifest.get("kind") != "sstre-build-manifest":
        raise PackageError("not an SSTRE build manifest")
    want = content_hash({"effectiveConfig": manifest["effectiveConfig"], "assets": manifest["assets"]})
    if want != manifest.get("planHash"):
        raise PackageError(f"planHash mismatch (plan edited?): recorded {manifest.get('planHash')}, actual {want}")


def _pack_entry(packs, pack_ref: dict, asset_id: str, role: str, want_sha: str):
    key = (pack_ref["packId"], pack_ref["version"])
    if key not in packs:
        raise PackageError(f"pack {key[0]}@{key[1]} not given (--pack-dir)")
    d, doc = packs[key]
    if pack_ref.get("sha256") and doc["_hash"] != pack_ref["sha256"]:
        raise PackageError(f"pack {key[0]}@{key[1]}: index hash differs from the plan")
    e = next((e for e in doc["entries"] if e["assetId"] == asset_id and e.get("role", "albedo") == role), None)
    if e is None or not e.get("file"):
        raise PackageError(f"pack {key[0]}: no file for {asset_id} ({role})")
    data = (d / e["file"]).read_bytes()
    if _bytes_sha(data) != _sha(want_sha):
        raise PackageError(f"pack {key[0]}: {e['file']} hash differs from the plan")
    return d / e["file"], _bytes_sha(data)


def package(plan_path: Path, out: Path, *, classic_roots: dict[str, Path], hd_dirs: list[Path] = (),
            pack_dirs: list[Path] = (), bc_encoder: Path | None = None, force_32bit: bool = True,
            targets: tuple[str, ...] = TARGETS, force: bool = False) -> dict:
    manifest = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    check_plan(manifest)
    eff = manifest["effectiveConfig"]
    profile = eff["platformProfile"]["profile"]
    bad = sorted(set(targets) - set(TARGETS))
    if bad:
        raise PackageError(f"unknown target(s): {', '.join(bad)}")
    out = Path(out)
    if out.exists() and any(out.iterdir()):
        if not (force and (out / MANIFEST_PATH).is_file()):
            raise PackageError(f"{out} is not empty (use --force to replace a previous package)")
        shutil.rmtree(out)
    enc = Encoder(bc_encoder)
    cidx = classic_index(classic_roots)
    hidx = hd_index(list(hd_dirs))
    packs = pack_index(list(pack_dirs))
    pack_refs = {p["packId"]: p for p in eff.get("aiPacks", []) + eff.get("overridePacks", [])}
    files: dict[str, bytes] = {}
    assets = []
    with tempfile.TemporaryDirectory(prefix="sstre-pkg-", dir=out.parent if out.parent.exists() else None) as td:
        tmp = Path(td)
        out_of_scope = 0
        for e in sorted(manifest["assets"], key=lambda e: e["assetId"]):
            if e["assetId"].split(":", 1)[0] not in classic_roots:
                out_of_scope += 1  # another game: not part of this overlay
                continue
            rec = _package_asset(e, cidx, hidx, packs, pack_refs, enc, tmp, files, profile,
                                 force_32bit=force_32bit, targets=targets)
            if rec is not None:
                assets.append(rec)
    settings = None
    if "raster" in targets or "rt" in targets:
        s = plat.settings_script(profile)
        if s is not None:
            path, data = s
            files[path] = data
            settings = {"script": path, "sha256": _bytes_sha(data),
                        "activation": profile["engineSettings"].get("activation", "command-line +script"),
                        "cvars": [{"name": c["name"], "value": c["value"]}
                                  for c in profile["engineSettings"]["cvars"]]}
    flist = [{"path": p, "sha256": _bytes_sha(b), "bytes": len(b)} for p, b in sorted(files.items())]
    body = {
        "games": sorted(classic_roots),
        "plan": {"planHash": manifest["planHash"], "effectiveConfigHash": manifest["effectiveConfigHash"],
                 "configId": eff.get("configId", ""), "platformProfile": eff["platformProfile"]["id"],
                 "platformProfileHash": eff["platformProfile"]["hash"],
                 "qualityProfile": eff["qualityProfile"]["id"],
                 "layers": [{"layer": l["layer"], "enabled": l["enabled"]} for l in eff["layers"]]},
        "options": {"targets": sorted(targets), "tex32bit": bool(force_32bit), "encoders": enc.info},
        "engineSettings": settings,
        "assets": assets,
        "files": flist,
    }
    doc = {
        "packageFormatVersion": PACKAGE_FORMAT_VERSION,
        "kind": "sstre-runtime-overlay",
        "generator": {"name": GENERATOR_NAME, "version": __version__},
        **body,
        "summary": dict(_summary(assets, flist), otherGameAssets=out_of_scope),
        "packageHash": content_hash(body),
        "localOnly": True,
    }
    for p, b in sorted(files.items()):
        dst = out / PurePosixPath(p)
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(b)
    (out / MANIFEST_PATH).parent.mkdir(parents=True, exist_ok=True)
    (out / MANIFEST_PATH).write_bytes(dumps_pretty(doc).encode("utf-8"))
    return doc


def _package_asset(e, cidx, hidx, packs, pack_refs, enc: Encoder, tmp: Path, files, profile, *,
                   force_32bit: bool, targets) -> dict | None:
    aid = e["assetId"]
    src = e["source"]
    proc = e["processing"]
    maps = [m for m in e["materialMaps"] if m["role"] in RT_SUFFIX]
    ai = proc.get("status") == "applied"
    if src["layer"] == "classic-base" and not ai and not e["materialMaps"]:
        return None
    rec = {"assetId": aid, "suppliedBy": e["suppliedBy"], "processedBy": e.get("processedBy"),
           "outputs": [], "skipped": []}
    if src.get("layoutChanged"):
        rec["skipped"].append({"target": "all", "reason": "layout-changed sources are not packaged"})
        return rec
    hit = cidx.get(aid)
    if hit is None:
        rec["skipped"].append({"target": "all", "reason": "Classic original not found in the given roots"})
        return rec
    raw = _read_member(*hit)
    csha = _bytes_sha(raw)
    if e["classic"].get("sha256") and csha != e["classic"]["sha256"]:
        raise PackageError(f"{aid}: Classic file differs from the plan ({csha})")
    orig = ct.decode(raw)
    vpath = hit[1].replace("\\", "/")
    rec["classic"] = {"sha256": csha, "px": [orig.width, orig.height], "firstMip": orig.first_mip,
                      "flags": orig.flags, "frames": orig.frame_count}
    # ---- albedo pixels
    if ai:
        o = proc["output"]
        path, fsha = _pack_entry(packs, pack_refs.get(o["packId"], {"packId": o["packId"], "version": o["version"]}),
                                 aid, "albedo", o["sha256"])
        albedo = _load_png(path)
        rec["albedoInput"] = {"kind": "ai-output", "packId": o["packId"], "version": o["version"],
                              "sha256": fsha, "px": list(o["px"]), "recipeHash": o.get("recipeHash"),
                              "provenanceSha256": o.get("provenanceSha256")}
    elif src["layer"] == "overrides":
        path, fsha = _pack_entry(packs, src["pack"], aid, "albedo", src["sha256"])
        albedo = _load_png(path)
        rec["albedoInput"] = {"kind": "override", "packId": src["pack"]["packId"], "sha256": fsha}
    elif src.get("kind") == "hd":
        h = hidx.get(src["id"])
        if h is None:
            rec["skipped"].append({"target": "all", "reason": f"HD source {src['id']} not in the image dirs"})
            return rec
        d, doc = h
        if _sha(doc.get("source_sha256")) != src.get("sha256"):
            raise PackageError(f"{aid}: HD source hash differs from the plan")
        img = (d / doc["image"]).read_bytes()
        albedo = _load_png(d / doc["image"])
        rec["albedoInput"] = {"kind": "hd", "id": src["id"], "sourceSha256": src["sha256"],
                              "imageSha256": _bytes_sha(img), "px": [albedo.shape[1], albedo.shape[0]]}
    else:
        albedo = orig.mip0().copy() if orig.frames else None
        rec["albedoInput"] = {"kind": "classic", "sha256": csha}
    if albedo is not None and not orig.has_alpha_channel:
        albedo[..., 3] = 255
    tex = {t["role"]: t for t in e["platform"]["textures"]}
    alb_t = tex.get("albedo")
    want = tuple(alb_t["targetPx"]) if alb_t else (orig.width, orig.height)
    albedo_new = rec["albedoInput"]["kind"] != "classic"
    # ---- raster
    rt_albedo = None
    if "raster" in targets and albedo_new:
        if orig.frame_count != 1 or orig.procedural_effect:
            rec["skipped"].append({"target": "raster", "reason": "multi-frame or effect texture"})
        else:
            steps = []
            fit = density_fit((orig.width, orig.height), orig.first_mip, want)
            if fit != want:
                steps.append(f"first-mip-density-fit:{want[0]}x{want[1]}->{fit[0]}x{fit[1]}")
            a = albedo
            if (a.shape[1], a.shape[0]) != fit:
                steps.append(f"resize:lanczos:{a.shape[1]}x{a.shape[0]}->{fit[0]}x{fit[1]}")
                a = resize(a, *fit)
                if not orig.has_alpha_channel:
                    a[..., 3] = 255
            new = ct.make_replacement(orig, [a], force_32bit=force_32bit)
            data = ct.encode(new)
            steps.append(f"tex-v4:mex={new.mex_width}x{new.mex_height}:firstMip={new.first_mip}:flags=0x{new.flags:x}")
            files[vpath] = data
            rec["outputs"].append({"target": "raster", "role": "albedo", "path": vpath, "format": "se1-tex-v4",
                                   "px": [new.width, new.height], "sha256": _bytes_sha(data),
                                   "bytes": len(data), "steps": steps})
            rt_albedo = a
    # ---- ray tracing
    if "rt" in targets and (albedo_new or maps):
        stem = str(PurePosixPath(vpath).with_suffix(""))
        if orig.frame_count != 1 or orig.procedural_effect or albedo is None:
            rec["skipped"].append({"target": "rt", "reason": "multi-frame or effect texture"})
        else:
            steps = []
            a = rt_albedo
            if a is None:
                a = albedo
                fit = density_fit((orig.width, orig.height), orig.first_mip, want) if albedo_new else \
                    (albedo.shape[1], albedo.shape[0])
                if (a.shape[1], a.shape[0]) != fit:
                    steps.append(f"resize:lanczos:{a.shape[1]}x{a.shape[0]}->{fit[0]}x{fit[1]}")
                    a = resize(a, *fit)
            fmt = (alb_t or {}).get("formats", {}).get("rt") or "rgba8"
            _emit_ktx(rec, files, enc, tmp, f"{RT_ROOT}/{stem}.ktx2", "albedo", a, fmt, steps)
            for m in sorted(maps, key=lambda m: m["role"]):
                _emit_map(rec, files, enc, tmp, hidx, m, tex.get(m["role"]), f"{RT_ROOT}/{stem}")
        for m in e["materialMaps"]:
            if m["role"] not in RT_SUFFIX:
                rec["skipped"].append({"target": "rt", "role": m["role"], "reason": "no RT slot for this map role"})
    return rec


def _emit_ktx(rec, files, enc, tmp, path, role, a, fmt, steps):
    data, used, esteps = enc.encode(a, fmt, tmp)
    files[path] = data
    rec["outputs"].append({"target": "rt", "role": role, "path": path, "format": used,
                           "plannedFormat": fmt, "px": [a.shape[1], a.shape[0]],
                           "sha256": _bytes_sha(data), "bytes": len(data), "steps": steps + esteps})


def _emit_map(rec, files, enc, tmp, hidx, m, tex, stem):
    cid, role = m["id"].rsplit("#", 1)
    h = hidx.get(cid)
    if h is None or not (h[1].get("companion_maps") or {}).get(role):
        rec["skipped"].append({"target": "rt", "role": role, "reason": f"map image for {cid} not found"})
        return
    d, doc = h
    p = d / doc["companion_maps"][role]
    a = _load_png(p)
    steps = [f"input:{_bytes_sha(p.read_bytes())}"]
    want = tuple(tex["targetPx"]) if tex else (a.shape[1], a.shape[0])
    if want[0] > a.shape[1] or want[1] > a.shape[0]:
        # the plan assumes the candidate size for maps; never upscale a smaller map
        steps.append(f"map-smaller-than-planned:{a.shape[1]}x{a.shape[0]}<{want[0]}x{want[1]}")
        want = (min(want[0], a.shape[1]), min(want[1], a.shape[0]))
    if role == "normal":
        lay = normal_layout(a)
        steps.append(f"normal-layout:{lay}->rgb")
        a = normal_to_rgb(a, lay)
        if (a.shape[1], a.shape[0]) != want:
            steps.append(f"resize:lanczos:{a.shape[1]}x{a.shape[0]}->{want[0]}x{want[1]}")
            a = renormalize(resize(a, *want))
    else:
        if (a.shape[1], a.shape[0]) != want:
            steps.append(f"resize:lanczos:{a.shape[1]}x{a.shape[0]}->{want[0]}x{want[1]}")
            a = resize(a, *want)
        steps.append("gloss(G)->rme:R=255-gloss,G=0,B=0")
        a = gloss_to_rme(a)
    fmt = (tex or {}).get("formats", {}).get("rt") or "rgba8"
    _emit_ktx(rec, files, enc, tmp, f"{stem}{RT_SUFFIX[role]}.ktx2", role, a, fmt, steps)
    rec["outputs"][-1]["mapId"] = m["id"]


def _summary(assets, flist) -> dict:
    from collections import Counter
    out = Counter()
    fmt = Counter()
    for a in assets:
        for o in a["outputs"]:
            out[f"{o['target']}:{o['role']}"] += 1
            fmt[o["format"]] += 1
    skipped = Counter(s["reason"] for a in assets for s in a["skipped"])
    return {"assets": len(assets), "outputs": dict(sorted(out.items())), "formats": dict(sorted(fmt.items())),
            "skipped": dict(sorted(skipped.items())), "files": len(flist),
            "bytes": sum(f["bytes"] for f in flist)}
