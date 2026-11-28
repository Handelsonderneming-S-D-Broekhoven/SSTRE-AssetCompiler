# SPDX-FileCopyrightText: 2026 Handelsonderneming S.D. Broekhoven, trading as ITEagle Europe
# SPDX-License-Identifier: GPL-3.0-only
"""Runtime overlay packager and KTX2 writer. Synthetic data only: every
texture is a generated pattern, every ID invented."""

from __future__ import annotations

import hashlib
import json
import struct
import sys
import zipfile
from pathlib import Path

import numpy as np
import pytest

pytest.importorskip("PIL")
sys.path.insert(0, str(Path(__file__).parent))
from layer_fixtures import cand, rec  # noqa: E402

from sstre_assetcompiler import classic_tex as ct  # noqa: E402
from sstre_assetcompiler import ktx2, layers, texio  # noqa: E402
from sstre_assetcompiler import package as pkg  # noqa: E402
from sstre_assetcompiler.cli import main  # noqa: E402

WALL = "classic_tfe:textures/syn/wall.tex"
PROP = "classic_tfe:models/syn/prop.tex"
MAPS = "classic_tfe:models/syn/maps.tex"
PLAIN = "classic_tfe:textures/syn/plain.tex"


def _pat(w, h, seed, alpha=False):
    rng = np.random.default_rng(seed)
    a = rng.integers(0, 256, (h, w, 4), dtype=np.uint8)
    if not alpha:
        a[..., 3] = 255
    return a


def _tex(w, h, first_mip, seed) -> bytes:
    t = ct.from_rgba([_pat(w, h, seed)], mex_width=w << first_mip, mex_height=h << first_mip, alpha=False)
    return ct.encode(t)


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _write(p: Path, doc) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(doc, indent=1), encoding="utf-8")
    return p


@pytest.fixture
def ws(tmp_path):
    root = tmp_path / "classic"
    root.mkdir()
    texs = {"Textures/Syn/Wall.tex": _tex(32, 32, 2, 1), "Models/Syn/Prop.tex": _tex(16, 16, 2, 2),
            "Models/Syn/Maps.tex": _tex(16, 16, 0, 3), "Textures/Syn/Plain.tex": _tex(8, 8, 0, 4)}
    with zipfile.ZipFile(root / "1_00c.gro", "w") as zf:
        for n, b in texs.items():
            zf.writestr(n, b)
    sha = {k.lower(): _sha(b) for k, b in texs.items()}
    hd = tmp_path / "hd"
    hd.mkdir()
    texio.save_png(_pat(32, 32, 10), hd / "prop.png")
    nm = np.zeros((32, 32, 4), np.uint8)  # two-channel layout: X in alpha, Y in green, R == B
    nm[..., 0] = nm[..., 2] = 128
    nm[..., 1] = 128
    nm[..., 3] = np.tile(np.linspace(40, 215, 32).astype(np.uint8), (32, 1))
    texio.save_png(nm, hd / "prop_nm.png")
    gm = _pat(32, 32, 11)
    texio.save_png(gm, hd / "prop_gm.png")
    texio.save_png(nm[:8, :8].copy(), hd / "maps_nm.png")  # smaller than the planned 16x16
    texio.save_png(_pat(16, 16, 12), hd / "maps.png")
    prop_c = cand("hd_tfe:syn/prop", (32, 32), (16, 16), maps={"normal": "n", "gloss": "g"})
    maps_c = cand("hd_tfe:syn/maps", (16, 16), (16, 16), maps={"normal": "n"})
    _write(hd / "prop.json", {"edition": "hd_tfe", "key": "syn/prop", "source_sha256": prop_c["source_sha256"],
                              "image": "prop.png", "companion_maps": {"normal": "prop_nm.png",
                                                                      "gloss": "prop_gm.png"}})
    _write(hd / "maps.json", {"edition": "hd_tfe", "key": "syn/maps", "source_sha256": maps_c["source_sha256"],
                              "image": "maps.png", "companion_maps": {"normal": "maps_nm.png"}})
    recs = [rec(WALL, classic_px=(32, 32)),
            rec(PROP, "hd", "R08_upscale_with_detail", category="props", classic_px=(16, 16),
                cands=[prop_c], selected="hd_tfe:syn/prop"),
            rec(MAPS, "classic_with_hd_maps", "R11_degraded_copy", classic_px=(16, 16), cands=[maps_c],
                maps=["normal"], maps_cand="hd_tfe:syn/maps"),
            rec(PLAIN, classic_px=(8, 8))]
    for r in recs:
        r["classic"]["source_sha256"] = sha[r["asset_id"].split(":", 1)[1]]
        _write(tmp_path / "records" / f"{r['record_id']}.json", r)
    ai = tmp_path / "packs" / "ai"
    ai.mkdir(parents=True)
    texio.save_png(_pat(64, 64, 20), ai / "wall.png")
    pack = {"packFormatVersion": "0.1.0", "packId": "syn-ai", "version": "1", "kind": "ai-enhancement",
            "qualityProfile": "conservative",
            "entries": [{"assetId": WALL, "role": "albedo", "file": "wall.png",
                         "sha256": "sha256:" + _sha((ai / "wall.png").read_bytes()), "px": [64, 64],
                         "input": {"sourceSha256": "sha256:" + sha["textures/syn/wall.tex"]},
                         "recipeHash": "sha256:" + "1" * 64, "qa": {"passed": True}}]}
    _write(ai / "pack.json", pack)
    cfg = _write(tmp_path / "config.json", {
        "configFormatVersion": "0.1.0", "configId": "syn-slice",
        "layers": {"ai-enhancement": {"qualityProfile": "conservative", "packs": [
            {"packId": "syn-ai", "version": "1", "path": "packs/ai/pack.json", "priority": 0,
             "kind": "ai-enhancement"}]}},
        "platformProfile": "pc-default"})
    m = layers.build_plan(cfg, [tmp_path / "records"])
    plan = _write(tmp_path / "plan.json", m)
    return {"root": root, "hd": hd, "ai": ai, "plan": plan, "tmp": tmp_path, "manifest": m}


def _run(ws, out, **kw):
    return pkg.package(ws["plan"], out, classic_roots={"classic_tfe": ws["root"]}, hd_dirs=[ws["hd"]],
                       pack_dirs=[ws["ai"]], **kw)


def _files(d: Path) -> dict:
    return {p.relative_to(d).as_posix(): _sha(p.read_bytes()) for p in sorted(d.rglob("*")) if p.is_file()}


def test_package_layout_and_provenance(ws):
    out = ws["tmp"] / "out"
    doc = _run(ws, out)
    files = _files(out)
    assert set(files) == {
        "Textures/Syn/Wall.tex", "Models/Syn/Prop.tex",
        "OverridenTextures/Compressed/Textures/Syn/Wall.ktx2",
        "OverridenTextures/Compressed/Models/Syn/Prop.ktx2",
        "OverridenTextures/Compressed/Models/Syn/Prop_n.ktx2",
        "OverridenTextures/Compressed/Models/Syn/Prop_rme.ktx2",
        "OverridenTextures/Compressed/Models/Syn/Maps.ktx2",
        "OverridenTextures/Compressed/Models/Syn/Maps_n.ktx2",
        "Scripts/SSTRE/TextureProfile.ini", "SSTRE/package-manifest.json"}
    wall = ct.decode((out / "Textures/Syn/Wall.tex").read_bytes())
    assert (wall.width, wall.mex_width, wall.first_mip) == (64, 128, 1)
    assert wall.flags & ct.FLAG_32BIT
    prop = ct.decode((out / "Models/Syn/Prop.tex").read_bytes())
    assert (prop.width, prop.mex_width) == (32, 64)
    hdr = ktx2.read_header((out / "OverridenTextures/Compressed/Models/Syn/Prop_n.ktx2").read_bytes())
    assert (hdr["format"], hdr["width"], hdr["levelCount"]) == ("rgba8", 32, 6)
    by_id = {a["assetId"]: a for a in doc["assets"]}
    assert PLAIN not in by_id and set(by_id) == {WALL, PROP, MAPS}
    assert by_id[WALL]["albedoInput"]["kind"] == "ai-output"
    assert by_id[PROP]["albedoInput"]["kind"] == "hd"
    assert by_id[MAPS]["albedoInput"]["kind"] == "classic"
    assert not any(o["target"] == "raster" for o in by_id[MAPS]["outputs"])  # Classic stays in the archive
    n = next(o for o in by_id[PROP]["outputs"] if o["role"] == "normal")
    assert "normal-layout:ag->rgb" in n["steps"] and "format-fallback:bc5->rgba8" in n["steps"]
    mn = next(o for o in by_id[MAPS]["outputs"] if o["role"] == "normal")
    assert mn["px"] == [8, 8] and any(x.startswith("map-smaller-than-planned") for x in mn["steps"])
    assert doc["engineSettings"]["cvars"][1] == {"name": "tex_iNormalSize", "value": 11}
    assert doc["plan"]["planHash"] == ws["manifest"]["planHash"]
    recorded = {f["path"]: f["sha256"] for f in doc["files"]}
    assert all(recorded[p] == "sha256:" + h for p, h in files.items() if p != pkg.MANIFEST_PATH)
    assert str(ws["tmp"]) not in (out / pkg.MANIFEST_PATH).read_text(encoding="utf-8")
    assert doc["games"] == ["classic_tfe"] and doc["summary"]["otherGameAssets"] == 0


def test_package_skips_other_games(ws):
    doc = pkg.package(ws["plan"], ws["tmp"] / "tse", classic_roots={"classic_tse": ws["root"]})
    assert doc["assets"] == [] and doc["summary"]["otherGameAssets"] == 4
    assert [f["path"] for f in doc["files"]] == ["Scripts/SSTRE/TextureProfile.ini"]


def test_package_is_deterministic(ws):
    a = _run(ws, ws["tmp"] / "a")
    b = _run(ws, ws["tmp"] / "b")
    assert a["packageHash"] == b["packageHash"]
    assert _files(ws["tmp"] / "a") == _files(ws["tmp"] / "b")


def test_package_options_and_refusals(ws):
    doc = _run(ws, ws["tmp"] / "r", targets=("raster",), force_32bit=False)
    assert all(o["target"] == "raster" for a in doc["assets"] for o in a["outputs"])
    assert not ct.decode((ws["tmp"] / "r/Textures/Syn/Wall.tex").read_bytes()).flags & ct.FLAG_32BIT
    with pytest.raises(pkg.PackageError, match="not empty"):
        _run(ws, ws["tmp"] / "r")
    _run(ws, ws["tmp"] / "r", force=True)
    bad = json.loads(ws["plan"].read_text())
    bad["assets"][0]["suppliedBy"] = "overrides"
    _write(ws["plan"], bad)
    with pytest.raises(pkg.PackageError, match="planHash"):
        _run(ws, ws["tmp"] / "x")


def test_package_refuses_changed_inputs(ws):
    wall = ws["ai"] / "wall.png"
    texio.save_png(_pat(64, 64, 99), wall)
    with pytest.raises(pkg.PackageError, match="hash differs"):
        _run(ws, ws["tmp"] / "x")


def test_cli_package(ws, capsys):
    out = ws["tmp"] / "cli"
    assert main(["package", "--plan", str(ws["plan"]), "--classic-root", f"classic_tfe={ws['root']}",
                 "--hd-images", str(ws["hd"]), "--pack-dir", str(ws["ai"]), "--out", str(out)]) == 0
    assert "packageHash sha256:" in capsys.readouterr().err
    assert main(["package", "--plan", str(ws["plan"]), "--classic-root", f"classic_tfe={ws['root']}",
                 "--out", str(out)]) == 1  # not empty, no --force


def test_conversions():
    a = np.zeros((4, 4, 4), np.uint8)
    a[..., 1] = 128
    a[..., 3] = np.array([0, 64, 192, 255], np.uint8)
    assert pkg.normal_layout(a) == "ag"
    n = pkg.normal_to_rgb(a, "ag").astype(int)
    v = (n[..., :3] / 127.5 - 1.0)
    assert np.allclose(np.sqrt((v ** 2).sum(-1)), 1.0, atol=0.02)
    assert n[0, 3, 0] == 255 and n[0, 0, 0] == 0  # X follows alpha
    g = np.zeros((2, 2, 4), np.uint8)
    g[..., 1] = [[0, 100], [200, 255]]
    r = pkg.gloss_to_rme(g)
    assert r[..., 0].tolist() == [[255, 155], [55, 0]] and not r[..., 1:3].any()
    assert pkg.density_fit((16, 16), 2, (128, 128)) == (64, 64)
    assert pkg.density_fit((16, 8), 3, (64, 64)) == (64, 32)
    assert pkg.density_fit((16, 16), 0, (64, 64)) == (16, 16)


def test_ktx2_writer_layout():
    img = np.arange(5 * 3 * 4, dtype=np.uint8).reshape(3, 5, 4)
    data = ktx2.write_rgba8(img, writer="test")
    h = ktx2.read_header(data)
    assert (h["vkFormat"], h["width"], h["height"], h["levelCount"], h["supercompression"]) == (37, 5, 3, 3, 0)
    lv = h["levels"]
    assert lv[0]["byteLength"] == 60 and lv[1]["byteLength"] == 2 * 1 * 4 and lv[2]["byteLength"] == 4
    assert lv[2]["byteOffset"] < lv[1]["byteOffset"] < lv[0]["byteOffset"]  # smallest level first
    assert all(x["byteOffset"] % 4 == 0 for x in lv)
    assert data[lv[0]["byteOffset"]:lv[0]["byteOffset"] + 60] == img.tobytes()
    dfd_off, dfd_len = struct.unpack_from("<2I", data, 48)
    assert struct.unpack_from("<I", data, dfd_off)[0] == dfd_len == 4 + 24 + 4 * 16
    assert b"KTXwriter\x00test\x00" in data
    with pytest.raises(ktx2.Ktx2Error):
        ktx2.read_header(b"not ktx" * 20)
