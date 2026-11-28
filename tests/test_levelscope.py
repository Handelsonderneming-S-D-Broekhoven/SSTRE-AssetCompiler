# SPDX-FileCopyrightText: 2026 Handelsonderneming S.D. Broekhoven, trading as ITEagle Europe
# SPDX-License-Identifier: GPL-3.0-only
"""Per-level asset scope and scoped plans. Synthetic world files and textures only."""

from __future__ import annotations

import json
import struct
import sys
import zipfile
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).parent))
from layer_fixtures import config, make_workspace, rec  # noqa: E402

from sstre_assetcompiler import classic_tex as ct  # noqa: E402
from sstre_assetcompiler import layers, levelscope  # noqa: E402
from sstre_assetcompiler.cli import main  # noqa: E402


def _dict(names) -> bytes:
    b = b"DICT" + struct.pack("<i", len(names))
    for n in names:
        raw = n.encode("latin-1")
        b += b"DFNM" + struct.pack("<i", len(raw)) + raw
    return b + b"DEND"


def _world(*dicts) -> bytes:
    return b"BUIV" + bytes(16) + b"DICT\xff\xff\xff\x7f junk " + b"".join(d + bytes(7) for d in dicts)


def _tex(w, first_mip, alpha=False) -> bytes:
    a = np.full((w, w, 4), 200, np.uint8)
    if alpha:
        a[0, 0, 3] = 0
    return ct.encode(ct.from_rgba([a], mex_width=w << first_mip, mex_height=w << first_mip))


@pytest.fixture
def install(tmp_path):
    root = tmp_path / "game"
    (root / "Levels").mkdir(parents=True)
    with zipfile.ZipFile(root / "1_00c.gro", "w") as zf:
        zf.writestr("Textures/Levels/Syn/Wall.tex", _tex(16, 2))
        zf.writestr("Models/Enemies/Syn/Body.tex", _tex(8, 1, alpha=True))
        zf.writestr("Textures/Interface/Syn.tex", _tex(4, 0))
        zf.writestr("Levels/B.wld", _world(_dict(["Textures\\Levels\\Syn\\Wall.tex", "Classes\\X.ecl"])))
    (root / "Levels" / "A.wld").write_bytes(_world(
        _dict(["Textures\\Levels\\Syn\\Wall.tex", "Textures\\Missing.tex"]),
        _dict(["Models\\Enemies\\Syn\\Body.tex", "Models\\Enemies\\Syn\\Body.mdl", "Sounds\\x.wav"])))
    return root


def test_world_dictionary_parses_all_complete_chunks():
    data = _world(_dict(["a.tex", "b.mdl"]), _dict(["c.tex"]))
    assert levelscope.world_dictionary(data) == ["a.tex", "b.mdl", "c.tex"]
    assert levelscope.world_dictionary(b"DICT" + struct.pack("<i", 2) + b"DFNM\x01\x00\x00\x00a") == []


def test_level_scope(install):
    doc = levelscope.level_scope(install, "classic_tfe", ["Levels/A.wld", "Levels/B.wld"])
    ids = [a["asset_id"] for a in doc["assets"]]
    assert ids == ["classic_tfe:models/enemies/syn/body.tex", "classic_tfe:textures/levels/syn/wall.tex"]
    body, wall = doc["assets"]
    assert (body["category"], body["alpha_mode"], body["first_mip"], body["width_px"]) == ("enemy", "blend", 1, 8)
    assert wall["levels"] == ["Levels/A.wld", "Levels/B.wld"] and wall["category"] == "architecture"
    assert doc["missing"] == ["classic_tfe:textures/missing.tex"]
    assert [lv["source"] for lv in doc["levels"]] == ["loose", "archive"]
    again = levelscope.level_scope(install, "classic_tfe", ["Levels/A.wld", "Levels/B.wld"])
    assert again["scopeHash"] == doc["scopeHash"]
    with pytest.raises(levelscope.ScopeError):
        levelscope.level_scope(install, "classic_tfe", ["Levels/None.wld"])


def test_fallback_categories():
    f = levelscope.fallback_category
    assert f("fonts/x.tex") == "font" and f("textures/interface/x.tex") == "ui"
    assert f("modelsmp/weapons/x.tex") == "weapon" and f("models/statues/x.tex") == "props"
    assert f("textures/background/x.tex") == "sky" and f("weird/x.tex") == "other"


def test_scoped_plan_uses_scope_facts_and_records(install, tmp_path):
    sc = tmp_path / "scope.json"
    assert main(["level-scope", str(install), "--edition", "classic_tfe", "--level", "Levels/A.wld",
                 "-o", str(sc)]) == 0
    other = "classic_tfe:textures/levels/syn/other.tex"
    wall = "classic_tfe:textures/levels/syn/wall.tex"
    p = make_workspace(tmp_path / "w", config(**{"ai-enhancement": {"qualityProfile": "conservative"}}),
                       [rec(wall, classic_px=(16, 16)), rec(other)])
    m = layers.build_plan(p, [tmp_path / "w" / "records"], scope=[sc])
    ids = [e["assetId"] for e in m["assets"]]
    assert ids == ["classic_tfe:models/enemies/syn/body.tex", wall]  # 'other' is outside the scope
    body = m["assets"][0]
    assert body["category"] == "enemy" and body["classic"]["firstMip"] == 1  # facts from the scope
    assert body["processing"]["status"] == "awaiting-output" and body["processing"]["plannedPx"] == [16, 16]
    sinfo = m["effectiveConfig"]["assetScope"]
    assert sinfo["assetIds"] == 2 and sinfo["sources"][0]["levels"] == ["Levels/A.wld"]
    m2 = layers.build_plan(p, [tmp_path / "w" / "records"], scope=[sc])
    assert m2["planHash"] == m["planHash"]
    lst = tmp_path / "ids.json"
    lst.write_text(json.dumps([wall]))
    m3 = layers.build_plan(p, [tmp_path / "w" / "records"], scope=[lst])
    assert [e["assetId"] for e in m3["assets"]] == [wall]


def test_scoped_manifest_matches_schema(install, tmp_path):
    from conftest import sstre_schemas_dir
    d = sstre_schemas_dir()
    if d is None or "assetScope" not in (d / "build-manifest.schema.json").read_text(encoding="utf-8"):
        pytest.skip("build-manifest schema with assetScope not available (set SSTRE_SCHEMAS_DIR)")
    jsonschema = pytest.importorskip("jsonschema")
    from referencing import Registry, Resource
    docs = {p.name: json.loads(p.read_text(encoding="utf-8")) for p in d.glob("*.schema.json")}
    reg = Registry().with_resources([(s["$id"], Resource.from_contents(s)) for s in docs.values()])
    sc = tmp_path / "scope.json"
    assert main(["level-scope", str(install), "--edition", "classic_tfe", "--level", "Levels/A.wld",
                 "-o", str(sc)]) == 0
    p = make_workspace(tmp_path / "w", config(), [rec("classic_tfe:textures/levels/syn/wall.tex")])
    m = layers.build_plan(p, [tmp_path / "w" / "records"], scope=[sc])
    v = jsonschema.Draft202012Validator(docs["build-manifest.schema.json"], registry=reg)
    errs = list(v.iter_errors(json.loads(json.dumps(m))))
    assert not errs, errs[0].message
