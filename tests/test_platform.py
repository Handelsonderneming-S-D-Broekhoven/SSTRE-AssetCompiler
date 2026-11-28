# SPDX-FileCopyrightText: 2026 Handelsonderneming S.D. Broekhoven, trading as ITEagle Europe
# SPDX-License-Identifier: GPL-3.0-only
"""Platform profiles: limits, clamping, formats, memory budget. Synthetic."""

from __future__ import annotations

import copy
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from layer_fixtures import A_CLASSIC, config, entry, plan, rec, cand  # noqa: E402

from sstre_assetcompiler import platform_profiles as plat  # noqa: E402


@pytest.fixture(params=plat.BUILTIN_PROFILES)
def profile(request):
    return plat.load_builtin(request.param)


def test_builtin_profiles_load(profile):
    assert profile["profileId"] in plat.BUILTIN_PROFILES
    plat.check_profile(profile)


def test_pc_default_is_the_exp016_upload_limit():
    p = plat.load_builtin("pc-default")
    lim = p["textureLimits"]
    assert lim["maxPixels"] == 2048 * 2048 == plat.upload_area_limit(p)  # tex_iNormalSize=11
    assert plat.violations(2048, 2048, lim) == []
    assert plat.violations(4096, 1024, lim) == []
    assert "max-pixels" in plat.violations(2048, 4096, lim)  # would be reduced at upload
    assert plat.clamp_size(4096, 4096, p)[0] == (2048, 2048)
    assert plat.clamp_size(8192, 4096, p)[0] == (2048, 1024)
    low = plat.load_builtin("pc-low-memory")
    assert plat.upload_area_limit(low) == 1024 * 1024 == low["textureLimits"]["maxPixels"]
    leg = plat.load_builtin("legacy-constrained")
    assert leg["status"] == "hypothetical"
    assert all(t["status"] == "not-validated" for t in leg["targets"])
    assert {"astc", "etc2", "palettised"} <= {t["targetId"] for t in leg["targets"]}


def test_clamp_policies_and_first_mip():
    p = plat.load_builtin("pc-default")
    (w, h), acts = plat.clamp_size(2048, 2048, p, classic_px=(256, 256), first_mip=1)
    assert (w, h) == (512, 512) and acts[0]["action"] == "first-mip-density-cap"
    (w, h), acts = plat.clamp_size(2048, 2048, p, classic_px=(256, 256), first_mip=1, keeps_mex=False)
    assert (w, h) == (2048, 2048) and acts == []
    fit = copy.deepcopy(p)
    fit["preprocessing"]["downscale"]["policy"] = "fit-exact"
    (w, h), acts = plat.clamp_size(3000, 3000, fit)
    assert w * h <= p["textureLimits"]["maxPixels"] and w == h == 2048
    assert acts[0]["detail"].startswith("fit-exact")
    leg = plat.load_builtin("legacy-constrained")
    (w, h), acts = plat.clamp_size(1000, 600, leg, classic_px=(1000, 600))  # per-axis power of two
    assert (w, h) == (512, 512)
    assert [a["action"] for a in acts] == ["round-down-power-of-two", "below-classic-resolution"]
    (w, h), acts = plat.clamp_size(2048, 1024, leg, classic_px=(2048, 1024))
    assert (w, h) == (512, 256)
    assert [a["action"] for a in acts] == ["downscale", "below-classic-resolution"]


def test_formats_per_role():
    p = plat.load_builtin("pc-default")
    assert plat.formats_for(p, "albedo", "opaque") == {"raster": "rgb8", "rt": "bc7"}
    assert plat.formats_for(p, "albedo", "blend") == {"raster": "rgba8", "rt": "bc7"}
    assert plat.formats_for(p, "normal", None) == {"raster": None, "rt": "bc5"}
    low = plat.load_builtin("pc-low-memory")
    assert plat.formats_for(low, "albedo", "opaque")["rt"] == "bc1"
    assert plat.texture_bytes(4, 4, "bc1", False) == 8
    assert plat.texture_bytes(5, 5, "bc7", False) == 64  # padded to 8x8 blocks
    assert plat.texture_bytes(2, 2, "rgba8", True) == 16 + 4
    assert plat.texture_bytes(8, 8, None, True) == 0
    assert plat.texture_bytes(6, 6, "astc-6x6", False) == 16


def test_profile_errors():
    p = plat.load_builtin("pc-default")
    for mutate, msg in [
        (lambda q: q.pop("targets"), "lacks 'targets'"),
        (lambda q: q["textureLimits"].update(maxPixels=0), "maxPixels"),
        (lambda q: q["targets"][0]["formats"].update(mask="bc9"), "unknown format"),
        (lambda q: q["targets"][0]["formats"].update(specular="bc4"), "role slot"),
        (lambda q: q["targets"][0]["formats"].pop("color-opaque"), "color-opaque"),
        (lambda q: q["targets"].append(dict(q["targets"][0])), "duplicate targetId"),
        (lambda q: q["memoryBudget"].update(accountingTarget="gpu"), "accountingTarget"),
        (lambda q: q["preprocessing"]["downscale"].update(policy="crop"), "downscale.policy"),
        (lambda q: q.__setitem__("targets", []), "at least one target"),
    ]:
        q = copy.deepcopy(p)
        mutate(q)
        with pytest.raises(plat.ProfileError, match=msg):
            plat.check_profile(q)
    with pytest.raises(plat.ProfileError, match="unknown platform profile"):
        plat.load_builtin("console-x")


def test_profile_clamping_in_plan(tmp_path):
    recs = [rec("classic_tfe:big.tex", "hd", "R08_upscale_with_detail", classic_px=(1024, 1024),
                cands=[cand("hd:big", (4096, 4096), (1024, 1024))], selected="hd:big"),
            rec(A_CLASSIC, classic_px=(1024, 512))]
    m = plan(tmp_path / "a", config(), recs)
    e = entry(m, "classic_tfe:big.tex")
    assert e["platform"]["textures"][0]["targetPx"] == [2048, 2048]
    assert e["platform"]["actions"][0]["action"] == "downscale"
    assert "downscale:halve-until-fit:lanczos3:linear-light" in e["platform"]["textures"][0]["preprocessing"]
    m = plan(tmp_path / "b", config(**{"ai-enhancement": {"qualityProfile": "standard"}}), recs)
    p = entry(m, A_CLASSIC)["processing"]
    assert p["plannedClampedFrom"] == [4096, 2048] and p["plannedPx"] == [2048, 1024]
    m = plan(tmp_path / "c", config(**{"ai-enhancement": {"qualityProfile": "standard"}},
                                    platformProfile="pc-low-memory"), recs)
    p = entry(m, A_CLASSIC)["processing"]
    assert p["status"] == "platform-capped"  # 1024x1024 upload area: no gain over 1024x512
    assert entry(m, "classic_tfe:big.tex")["platform"]["textures"][0]["targetPx"] == [1024, 1024]
    assert m["effectiveConfig"]["platformProfile"]["id"] == "pc-low-memory"


def test_inline_profile_and_budget(tmp_path):
    prof = plat.load_builtin("pc-default")
    prof = dict(prof, profileId="tiny-budget",
                memoryBudget={"bytes": 300_000, "accountingTarget": "raster", "includeMips": False,
                              "policy": "reduce-largest"})
    prof["preprocessing"]["downscale"]["neverBelowClassic"] = True
    recs = [rec(f"classic_tfe:t{i}.tex", "hd", "R08_upscale_with_detail", classic_px=(64, 64),
                cands=[cand(f"hd:t{i}", (512, 512), (64, 64))], selected=f"hd:t{i}") for i in range(3)]
    m = plan(tmp_path / "a", config(platformProfile=prof), recs)
    b = m["summary"]["budget"]
    assert b["estimatedBytesBefore"] == 3 * 512 * 512 * 3
    assert b["withinBudget"] and b["estimatedBytes"] <= 300_000 and b["budgetHalvings"] > 0
    sizes = [entry(m, f"classic_tfe:t{i}.tex")["platform"]["textures"][0]["targetPx"] for i in range(3)]
    # deterministic order: largest first, ties by asset ID
    assert sizes == [[128, 128], [128, 128], [256, 256]]
    assert b["estimatedBytes"] == 2 * 128 * 128 * 3 + 256 * 256 * 3
    # never below Classic: an impossible budget stays over budget
    prof2 = dict(prof, memoryBudget=dict(prof["memoryBudget"], bytes=10))
    m = plan(tmp_path / "b", config(platformProfile=prof2), recs)
    assert not m["summary"]["budget"]["withinBudget"]
    assert all(entry(m, f"classic_tfe:t{i}.tex")["platform"]["textures"][0]["targetPx"] == [64, 64]
               for i in range(3))
    report = dict(prof, memoryBudget=dict(prof["memoryBudget"], policy="report"))
    m = plan(tmp_path / "c", config(platformProfile=report), recs)
    assert m["summary"]["budget"]["budgetHalvings"] == 0 and not m["summary"]["budget"]["withinBudget"]


def test_ai_target_respects_first_mip_and_budget(tmp_path):
    from layer_fixtures import make_workspace, standard_records, write_json
    from sstre_assetcompiler import layers
    p = make_workspace(tmp_path / "a", config(**{"ai-enhancement": {"qualityProfile": "standard"}}),
                       standard_records())
    facts = write_json(tmp_path / "a" / "facts.json", [{"asset_id": A_CLASSIC, "first_mip": 1}])
    m = layers.build_plan(p, [tmp_path / "a" / "records"], facts)
    proc = entry(m, A_CLASSIC)["processing"]
    assert proc["plannedPx"] == [512, 512] and proc["plannedClampedFrom"] == [1024, 1024]
    write_json(facts, [{"asset_id": A_CLASSIC, "first_mip": 0}])
    m = layers.build_plan(p, [tmp_path / "a" / "records"], facts)
    e = entry(m, A_CLASSIC)
    assert e["processing"]["status"] == "platform-capped"
    assert next(s for s in e["layers"] if s["layer"] == "ai-enhancement")["status"] == "platform-capped"
    # the memory budget counts planned AI sizes and reduces them first
    prof = plat.load_builtin("pc-default")
    prof["memoryBudget"] = {"bytes": 3 * 128 * 128 * 3, "accountingTarget": "raster", "includeMips": False,
                            "policy": "reduce-largest"}
    recs = [rec(f"classic_tfe:s{i}.tex", classic_px=(64, 64)) for i in range(3)]
    m = plan(tmp_path / "b", config(**{"ai-enhancement": {"qualityProfile": "standard"}}, platformProfile=prof), recs)
    b = m["summary"]["budget"]
    assert b["estimatedBytesBefore"] == 3 * 256 * 256 * 3 and b["estimatedBytesWithoutPendingAi"] == 3 * 64 * 64 * 3
    assert b["withinBudget"]
    assert [entry(m, f"classic_tfe:s{i}.tex")["processing"]["plannedPx"] for i in range(3)] == [[128, 128]] * 3
    prof["memoryBudget"]["bytes"] = 3 * 64 * 64 * 3
    m = plan(tmp_path / "c", config(**{"ai-enhancement": {"qualityProfile": "standard"}}, platformProfile=prof), recs)
    assert {entry(m, f"classic_tfe:s{i}.tex")["processing"]["status"] for i in range(3)} == {"platform-capped"}


def test_engine_settings_script_is_deterministic():
    p = plat.load_builtin("pc-default")
    path, data = plat.settings_script(p)
    assert path == "Scripts/SSTRE/TextureProfile.ini"
    text = data.decode("ascii")
    assert "\r\n" in text and "\n" not in text.replace("\r\n", "")
    body = [ln for ln in text.split("\r\n") if ln and not ln.startswith("//")]
    assert body[:3] == ["sam_iVideoSetup = 3;", "tex_iNormalSize = 11;", "tex_iNormalQuality = 22;"]
    assert body[-1].startswith('Echo("SSTRE: engine settings pc-default')
    assert plat.settings_script(copy.deepcopy(p)) == (path, data)
    low = plat.settings_script(plat.load_builtin("pc-low-memory"))[1].decode()
    assert "tex_iNormalSize = 10;" in low
    assert plat.settings_script(plat.load_builtin("legacy-constrained")) is None
    q = copy.deepcopy(p)
    q["engineSettings"]["cvars"].append({"name": "sam_strX", "value": "a b"})
    q["engineSettings"]["cvars"].append({"name": "gfx_fX", "value": 0.5})
    t = plat.settings_script(q)[1].decode()
    assert 'sam_strX = "a b";' in t and "gfx_fX = 0.5;" in t


def test_engine_settings_and_budget_errors():
    p = plat.load_builtin("pc-default")
    for mutate, msg in [
        (lambda q: q["engineSettings"].update(script="Scripts/GLSettings/Initial.ini"), "GLSettings"),
        (lambda q: q["engineSettings"].update(script="../x.ini"), "relative"),
        (lambda q: q["engineSettings"]["cvars"].append({"name": "tex_iNormalSize", "value": 1}), "duplicate"),
        (lambda q: q["engineSettings"]["cvars"].append({"name": "bad name", "value": 1}), "invalid"),
        (lambda q: q["engineSettings"]["cvars"].append({"name": "x_b", "value": True}), "integer"),
        (lambda q: q["engineSettings"]["cvars"].append({"name": "x_s", "value": 'a"b'}), "quotes"),
        (lambda q: q["engineSettings"]["cvars"][1].update(value=10), "upload area"),
        (lambda q: q["additionalBudgets"].append(dict(q["additionalBudgets"][0])), "duplicate budgetId"),
        (lambda q: q["additionalBudgets"][0].update(accountingTarget="gpu"), "accountingTarget"),
        (lambda q: q["additionalBudgets"][0].update(accountingFormat="xyz"), "accountingFormat"),
        (lambda q: q["additionalBudgets"][0].update(scope="level"), "scope"),
        (lambda q: q["additionalBudgets"][0].update(bytes=0), "positive"),
    ]:
        q = copy.deepcopy(p)
        mutate(q)
        with pytest.raises(plat.ProfileError, match=msg):
            plat.check_profile(q)


def test_vulkan_pool_budget_per_game(tmp_path):
    prof = plat.load_builtin("pc-default")
    pool = prof["additionalBudgets"][0]
    assert pool["bytes"] == 536870912 == 256 * 256 * 4 * 4 * 512 * 3 // 3  # EXP-016 pool size
    # shrink the pool so that 2 HD textures of one game do not fit; RGBA8 is counted, not rgb8
    pool["bytes"] = 512 * 512 * 4 + 256 * 256 * 4
    pool["includeMips"] = False
    recs = [rec(f"{g}:t{i}.tex", "hd", "R08_upscale_with_detail", classic_px=(128, 128),
                cands=[cand(f"hd:{g}{i}", (512, 512), (128, 128))], selected=f"hd:{g}{i}")
            for g in ("classic_tfe", "classic_tse") for i in range(2)]
    m = plan(tmp_path / "a", config(platformProfile=prof), recs)
    extra = m["summary"]["budget"]["additionalBudgets"]
    assert [(b["budgetId"], b["group"]) for b in extra] == [("vulkan-texture-pool", "classic_tfe"),
                                                            ("vulkan-texture-pool", "classic_tse")]
    for b in extra:
        assert b["estimatedBytesBefore"] == 2 * 512 * 512 * 4 and b["withinBudget"]
        assert b["accountingFormat"] == "rgba8" and b["budgetHalvings"] == 1
    for g in ("classic_tfe", "classic_tse"):
        sizes = [entry(m, f"{g}:t{i}.tex")["platform"]["textures"][0]["targetPx"] for i in range(2)]
        assert sizes == [[256, 256], [512, 512]]  # ties broken by asset ID
        act = entry(m, f"{g}:t0.tex")["platform"]["actions"][-1]
        assert act == {"action": "budget-halve", "from": [512, 512], "to": [256, 256],
                       "detail": "vulkan-texture-pool"}
    # the main (2 GiB, report) estimate is refreshed after the reduction
    assert m["summary"]["budget"]["estimatedBytes"] == sum(
        e["platform"]["estimatedBytes"] for e in m["assets"])


def test_budget_reduces_pending_ai_targets_before_existing_sizes(tmp_path):
    from layer_fixtures import make_workspace
    from sstre_assetcompiler import layers
    big, small = "classic_tfe:textures/syn/big.tex", "classic_tfe:textures/syn/small.tex"
    recs = [rec(big, "hd", "R08_upscale_with_detail", category="props", classic_px=(64, 64),
                cands=[cand("hd:big", (256, 256), (64, 64))], selected="hd:big"),
            rec(small, classic_px=(32, 32))]
    prof = plat.load_builtin("pc-default")
    prof["memoryBudget"] = {"bytes": 256 * 256 * 3 + 32 * 32 * 3, "accountingTarget": "raster",
                            "includeMips": False, "policy": "reduce-largest"}
    p = make_workspace(tmp_path / "a", config(**{"ai-enhancement": {"qualityProfile": "standard"}},
                                              platformProfile=prof), recs)
    m = layers.build_plan(p, [tmp_path / "a" / "records"])
    # the existing (larger) HD source is kept; the pending x4 target is cut first
    assert entry(m, big)["platform"]["textures"][0]["targetPx"] == [256, 256]
    assert entry(m, small)["processing"]["status"] == "platform-capped"
    assert m["summary"]["budget"]["withinBudget"] and m["summary"]["budget"]["budgetHalvings"] == 2


def test_budget_on_pending_target_keeps_map_sizes(tmp_path):
    from layer_fixtures import make_workspace
    from sstre_assetcompiler import layers
    a = "classic_tfe:models/syn/m.tex"
    recs = [rec(a, "classic_with_hd_maps", "R11_degraded_copy", category="props", classic_px=(64, 64),
                cands=[cand("hd:m", (64, 64), (64, 64), maps={"normal": "n"})], maps=["normal"],
                maps_cand="hd:m")]
    prof = plat.load_builtin("pc-default")
    prof["memoryBudget"] = {"bytes": 64 * 64 * 3 + 1, "accountingTarget": "raster", "includeMips": False,
                            "policy": "reduce-largest"}
    p = make_workspace(tmp_path / "a", config(**{"ai-enhancement": {"qualityProfile": "conservative"}},
                                              platformProfile=prof), recs)
    e = entry(layers.build_plan(p, [tmp_path / "a" / "records"]), a)
    assert e["processing"]["status"] == "platform-capped"
    assert next(t for t in e["platform"]["textures"] if t["role"] == "normal")["targetPx"] == [64, 64]
