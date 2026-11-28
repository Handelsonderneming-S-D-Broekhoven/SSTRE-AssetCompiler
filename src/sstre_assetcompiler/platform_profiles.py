# SPDX-FileCopyrightText: 2026 Handelsonderneming S.D. Broekhoven, trading as ITEagle Europe
# SPDX-License-Identifier: GPL-3.0-only
"""Declarative platform (target) profiles for textures (ADR-0009 rule 5).

A profile is data (umbrella ``schemas/platform-profile.schema.json``). It sets
texture size limits, the containers and pixel/compression formats per render
target, the mip policy, a memory budget and the preprocessing steps. Profiles
are independent of the asset layers: the same layer selection can be served
to different targets by switching the profile.

This module applies a profile to planned textures: it clamps sizes
(deterministic power-of-two halving or exact fit), picks a format per target
and texture role, estimates memory and enforces the budget. Every change is
recorded as an action so the build manifest can explain the final size.

Built-in profiles live in ``data/platform-profiles/``. ``pc-default`` carries
the upload limit recommended by EXP-016 (``tex_iNormalSize=11``: the runtime
uploads at most a 2048x2048 area); ``legacy-constrained`` is a
**hypothetical** illustration and contains no platform-SDK information.

Optional profile sections (SSTRE sprint 2, VS-A):

``engineSettings``
    console variables the runtime needs for this profile (e.g. the texture
    upload size and quality). The packager writes them to an SSTRE settings
    script (default ``Scripts/SSTRE/TextureProfile.ini``) that is activated
    with ``+script`` on the command line; the original ``GLSettings``
    scripts are never modified. ``tex_iNormalSize`` = N caps every upload at
    an area of 4^N pixels (EXP-016), so ``textureLimits.maxPixels`` must not
    exceed 4^N: anything larger would be downscaled again at load time.
``additionalBudgets``
    further memory constraints next to ``memoryBudget``, e.g. the fixed
    Classic-VK Vulkan texture pool (EXP-016: about 537 MB, every format
    stored as RGBA8). ``scope: per-game`` accounts each game (asset-ID
    prefix) separately, since one runtime loads one game.
"""

from __future__ import annotations

import heapq
import json
import re
from importlib import resources

PROFILE_FORMAT_VERSION = "0.1.0"
BUILTIN_PROFILES = ("pc-default", "pc-low-memory", "legacy-constrained")

# Bits per pixel of the formats a profile may name (block formats: block bits
# / block pixels). Palettised: 8-bit indices; the palette is not counted.
FORMAT_BPP = {
    "rgba8": 32.0, "rgb8": 24.0, "rgba4444": 16.0, "rgba5551": 16.0, "rgb565": 16.0,
    "bc1": 4.0, "bc3": 8.0, "bc4": 4.0, "bc5": 8.0, "bc7": 8.0,
    "astc-4x4": 8.0, "astc-6x6": 128.0 / 36.0, "astc-8x8": 2.0,
    "etc2-rgb8": 4.0, "etc2-rgba8": 8.0, "eac-r11": 4.0, "eac-rg11": 8.0,
    "pal8": 8.0, "l8": 8.0, "la8": 16.0,
}
ROLE_SLOTS = ("color-opaque", "color-alpha", "normal", "mask")
DEFAULT_SETTINGS_SCRIPT = "Scripts/SSTRE/TextureProfile.ini"
_CVAR_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_SCRIPT_PATH = re.compile(r"^Scripts/[A-Za-z0-9_][A-Za-z0-9_./-]{0,200}\.ini$")
MAP_ROLES = ("normal", "gloss", "ao", "height")


class ProfileError(ValueError):
    pass


def load_builtin(profile_id: str) -> dict:
    if profile_id not in BUILTIN_PROFILES:
        raise ProfileError(f"unknown platform profile '{profile_id}' "
                           f"(built in: {', '.join(BUILTIN_PROFILES)})")
    text = resources.files("sstre_assetcompiler").joinpath(
        "data", "platform-profiles", f"{profile_id}.json").read_text(encoding="utf-8")
    prof = json.loads(text)
    check_profile(prof)
    return prof


def check_profile(p: dict) -> None:
    """Semantic checks beyond the JSON schema (kept dependency-free)."""
    for key in ("profileFormatVersion", "profileId", "status", "textureLimits", "targets",
                "mipPolicy", "memoryBudget", "preprocessing"):
        if key not in p:
            raise ProfileError(f"platform profile lacks '{key}'")
    lim = p["textureLimits"]
    for key in ("maxWidth", "maxHeight", "maxPixels"):
        if not isinstance(lim.get(key), int) or lim[key] < 1:
            raise ProfileError(f"textureLimits.{key} must be a positive integer")
    if not p["targets"]:
        raise ProfileError("a platform profile needs at least one target")
    ids = [t["targetId"] for t in p["targets"]]
    if len(set(ids)) != len(ids):
        raise ProfileError("duplicate targetId in platform profile")
    for t in p["targets"]:
        for slot, fmt in t.get("formats", {}).items():
            if slot not in ROLE_SLOTS:
                raise ProfileError(f"target {t['targetId']}: unknown role slot '{slot}'")
            if fmt not in FORMAT_BPP:
                raise ProfileError(f"target {t['targetId']}: unknown format '{fmt}'")
        if "color-opaque" not in t.get("formats", {}):
            raise ProfileError(f"target {t['targetId']}: 'color-opaque' format required")
    acc = p["memoryBudget"].get("accountingTarget")
    if acc not in ids:
        raise ProfileError(f"memoryBudget.accountingTarget '{acc}' is not a target of the profile")
    if p["preprocessing"]["downscale"]["policy"] not in ("halve-until-fit", "fit-exact"):
        raise ProfileError("preprocessing.downscale.policy must be halve-until-fit or fit-exact")
    _check_engine_settings(p)
    seen = set()
    for b in p.get("additionalBudgets", []):
        bid = b.get("budgetId")
        if not bid or bid in seen or bid == "memory-budget":
            raise ProfileError(f"additionalBudgets: missing, reserved or duplicate budgetId {bid!r}")
        seen.add(bid)
        if not isinstance(b.get("bytes"), int) or b["bytes"] < 1:
            raise ProfileError(f"budget {bid}: bytes must be a positive integer")
        if b.get("accountingTarget") not in ids:
            raise ProfileError(f"budget {bid}: accountingTarget is not a target of the profile")
        if b.get("accountingFormat") is not None and b["accountingFormat"] not in FORMAT_BPP:
            raise ProfileError(f"budget {bid}: unknown accountingFormat")
        if b.get("policy") not in ("report", "reduce-largest"):
            raise ProfileError(f"budget {bid}: policy must be report or reduce-largest")
        if b.get("scope", "all") not in ("all", "per-game"):
            raise ProfileError(f"budget {bid}: scope must be all or per-game")


def _check_engine_settings(p: dict) -> None:
    es = p.get("engineSettings")
    if es is None:
        return
    script = es.get("script", DEFAULT_SETTINGS_SCRIPT)
    if not _SCRIPT_PATH.match(script) or ".." in script.split("/"):
        raise ProfileError(f"engineSettings.script {script!r} must be a relative Scripts/....ini path")
    if script.casefold().startswith("scripts/glsettings/"):
        raise ProfileError("engineSettings.script must not replace a shipped GLSettings script")
    names = set()
    for cv in es.get("cvars", []):
        n = cv.get("name", "")
        if not _CVAR_NAME.match(n) or n in names:
            raise ProfileError(f"engineSettings: invalid or duplicate cvar name {n!r}")
        names.add(n)
        v = cv.get("value")
        if isinstance(v, bool) or not isinstance(v, (int, float, str)):
            raise ProfileError(f"engineSettings: cvar {n} needs an integer, number or string value")
        if isinstance(v, str) and any(c in v for c in '"\\\r\n'):
            raise ProfileError(f"engineSettings: cvar {n}: quotes, backslashes and newlines are not allowed")
    area = upload_area_limit(p)
    if area is not None and p["textureLimits"]["maxPixels"] > area:
        raise ProfileError(f"textureLimits.maxPixels {p['textureLimits']['maxPixels']} exceeds the "
                           f"runtime upload area {area} implied by engineSettings tex_iNormalSize")


def upload_area_limit(p: dict) -> int | None:
    """Largest uploaded texture area implied by ``tex_iNormalSize`` (EXP-016:
    the runtime skips mip levels until the area is <= 4^N)."""
    for cv in (p.get("engineSettings") or {}).get("cvars", []):
        if cv.get("name") == "tex_iNormalSize" and isinstance(cv.get("value"), int):
            return 4 ** cv["value"]
    return None


def _cvar_literal(v) -> str:
    if isinstance(v, str):
        return f'"{v}"'
    if isinstance(v, float):
        return repr(v)
    return str(int(v))


def settings_script(profile: dict) -> tuple[str, bytes] | None:
    """(relative path, bytes) of the SSTRE engine settings script for a
    profile, or None when the profile has no engine settings. Deterministic:
    the bytes depend only on the profile. CRLF like the shipped scripts."""
    es = profile.get("engineSettings")
    if not es or not es.get("cvars"):
        return None
    path = es.get("script", DEFAULT_SETTINGS_SCRIPT)
    lines = [
        "// SSTRE engine settings for platform profile '" + profile["profileId"] + "'.",
        "// Generated by sstre-assetcompiler from the platform profile; do not edit.",
        "// Activate with: SeriousSam.exe +script " + path.replace("/", "\\"),
        "// or from another startup script: include \"" + path.replace("/", "\\") + "\";",
        "// (only the last +script argument on a command line is executed).",
        "// The original Scripts/GLSettings files are not modified.",
        "",
    ]
    for cv in es["cvars"]:
        if cv.get("note"):
            lines.append(f"// {cv['note']}")
        lines.append(f"{cv['name']} = {_cvar_literal(cv['value'])};")
    lines += ["", f'Echo("SSTRE: engine settings {profile["profileId"]} applied.\\n");', ""]
    return path, "\r\n".join(lines).encode("ascii")


# ------------------------------------------------------------ size limits --

def _is_pow2(n: int) -> bool:
    return n > 0 and (n & (n - 1)) == 0


def _floor_pow2(n: int) -> int:
    return 1 << (max(1, n).bit_length() - 1)


def violations(w: int, h: int, lim: dict) -> list[str]:
    out = []
    if w > lim["maxWidth"]:
        out.append("max-width")
    if h > lim["maxHeight"]:
        out.append("max-height")
    if "maxLongEdge" in lim and max(w, h) > lim["maxLongEdge"]:
        out.append("max-long-edge")
    if "maxShortEdge" in lim and min(w, h) > lim["maxShortEdge"]:
        out.append("max-short-edge")
    if w * h > lim["maxPixels"]:
        out.append("max-pixels")
    if lim.get("requirePowerOfTwo") and not (_is_pow2(w) and _is_pow2(h)):
        out.append("power-of-two")
    return out


def clamp_size(w: int, h: int, profile: dict, *, classic_px: tuple[int, int] | None = None,
               first_mip: int | None = None, keeps_mex: bool = True) -> tuple[tuple[int, int], list[dict]]:
    """Clamp a desired size to the profile limits. Returns ((w, h), actions)."""
    lim = profile["textureLimits"]
    policy = profile["preprocessing"]["downscale"]["policy"]
    actions: list[dict] = []
    req = (w, h)
    # EXP-012: with identical mex the raster path supports density <= 2^firstMip.
    if (lim.get("respectFirstMipDensity") and keeps_mex and first_mip is not None
            and classic_px is not None):
        cw, ch = classic_px[0] << first_mip, classic_px[1] << first_mip
        if w > cw or h > ch:
            nw, nh = w, h
            while nw > cw or nh > ch:
                nw, nh = max(1, nw // 2), max(1, nh // 2)
            actions.append({"action": "first-mip-density-cap", "from": [w, h], "to": [nw, nh],
                            "detail": f"firstMip={first_mip}"})
            w, h = nw, nh
    if lim.get("requirePowerOfTwo") and not (_is_pow2(w) and _is_pow2(h)):
        nw, nh = _floor_pow2(w), _floor_pow2(h)
        actions.append({"action": "round-down-power-of-two", "from": [w, h], "to": [nw, nh]})
        w, h = nw, nh
    v = violations(w, h, lim)
    if not v:
        return (w, h), actions + (_below_classic(w, h, classic_px, req) if (w, h) != req else [])
    ow, oh = w, h
    if policy == "halve-until-fit":
        steps = 0
        while violations(w, h, lim):
            if w == 1 and h == 1:
                break
            w, h = max(1, w // 2), max(1, h // 2)
            steps += 1
        actions.append({"action": "downscale", "from": [ow, oh], "to": [w, h],
                        "detail": f"halve x{steps}; limits: {','.join(v)}"})
    else:  # fit-exact: largest same-aspect size within all limits
        s = min(lim["maxWidth"] / w, lim["maxHeight"] / h, (lim["maxPixels"] / (w * h)) ** 0.5)
        if "maxLongEdge" in lim:
            s = min(s, lim["maxLongEdge"] / max(w, h))
        if "maxShortEdge" in lim:
            s = min(s, lim["maxShortEdge"] / min(w, h))
        w, h = max(1, int(w * s)), max(1, int(h * s))
        while violations(w, h, lim) and (w > 1 or h > 1):  # integer rounding guard
            w, h = max(1, w - 1), max(1, h - 1)
        actions.append({"action": "downscale", "from": [ow, oh], "to": [w, h],
                        "detail": f"fit-exact; limits: {','.join(v)}"})
    return (w, h), actions + _below_classic(w, h, classic_px, req)


def _below_classic(w: int, h: int, classic_px, req: tuple[int, int]) -> list[dict]:
    if classic_px is not None and (w < classic_px[0] or h < classic_px[1]):
        return [{"action": "below-classic-resolution", "from": list(req), "to": [w, h],
                 "detail": f"Classic {classic_px[0]}x{classic_px[1]} exceeds the profile limits"}]
    return []


# ---------------------------------------------------------------- formats --

def slot_for(role: str, alpha_mode: str | None) -> str:
    if role == "albedo":
        return "color-alpha" if alpha_mode in ("cutout", "blend") else "color-opaque"
    if role == "normal":
        return "normal"
    return "mask"


def formats_for(profile: dict, role: str, alpha_mode: str | None) -> dict:
    """Format per target for one texture role; None when the target cannot
    take the role (e.g. a raster target without material maps)."""
    slot = slot_for(role, alpha_mode)
    out = {}
    for t in sorted(profile["targets"], key=lambda t: t["targetId"]):
        f = t.get("formats", {})
        # A missing slot means the target cannot take this role; alpha is never
        # silently dropped into an opaque format.
        out[t["targetId"]] = f.get(slot)
    return out


def texture_bytes(w: int, h: int, fmt: str | None, include_mips: bool) -> int:
    if fmt is None:
        return 0
    bpp = FORMAT_BPP[fmt]
    total = 0.0
    while True:
        if fmt.startswith(("bc", "etc2", "eac", "astc")):
            bw = 4 if not fmt.startswith("astc") else int(fmt.split("-")[1].split("x")[0])
            bx, by = -(-w // bw), -(-h // bw)
            total += bx * by * bw * bw * bpp / 8.0
        else:
            total += w * h * bpp / 8.0
        if not include_mips or (w == 1 and h == 1):
            break
        w, h = max(1, w // 2), max(1, h // 2)
    return int(round(total))


def _budget_px(t: dict) -> list[int]:
    """Size that counts for the budget: the planned AI size where an output
    is still awaited, else the target size."""
    return t.get("plannedPx") or t["targetPx"]


def asset_bytes(textures: list[dict], profile: dict, *, planned: bool = True,
                target: str | None = None, include_mips: bool | None = None,
                fmt_override: str | None = None) -> int:
    """Bytes of one asset's textures on the accounting target. A texture the
    target does not take counts 0; ``fmt_override`` counts every texture the
    target does take in that format (e.g. Vulkan stores everything as RGBA8)."""
    mb = profile["memoryBudget"]
    target = mb["accountingTarget"] if target is None else target
    inc = mb.get("includeMips", True) if include_mips is None else include_mips
    total = 0
    for t in textures:
        w, h = _budget_px(t) if planned else t["targetPx"]
        fmt = t["formats"].get(target)
        if fmt is not None and fmt_override:
            fmt = fmt_override
        total += texture_bytes(w, h, fmt, inc)
    return total


def _game_of(asset_id: str) -> str:
    return asset_id.split(":", 1)[0] if ":" in asset_id else ""


def _phase(e: dict) -> int:
    return 0 if any("plannedPx" in t for t in e["platform"]["textures"]) else 1


def _enforce(entries: list[dict], profile: dict, *, budget: int | None, policy: str | None,
             target: str, include_mips: bool, fmt_override: str | None, label: str,
             record_bytes: bool) -> dict:
    never_below = profile["preprocessing"]["downscale"].get("neverBelowClassic", True)

    def size(e, planned=True):
        return asset_bytes(e["platform"]["textures"], profile, planned=planned, target=target,
                           include_mips=include_mips, fmt_override=fmt_override)
    sizes = {e["assetId"]: size(e) for e in entries}
    total = sum(sizes.values())
    before = total
    halvings = 0
    if budget is not None and total > budget and policy == "reduce-largest":
        by_id = {e["assetId"]: e for e in entries}
        # Pending AI targets (plannedPx) are reduced before sizes that exist
        # (Classic, HD or an AI output already produced); inside each phase
        # the largest asset goes first, ties by asset ID.
        heap = [(_phase(by_id[aid]), -b, aid) for aid, b in sizes.items() if b > 0]
        heapq.heapify(heap)
        while total > budget and heap:
            _, nb, aid = heapq.heappop(heap)
            e = by_id[aid]
            tex = e["platform"]["textures"]
            alb = next((t for t in tex if t["role"] == "albedo"), tex[0])
            w, h = _budget_px(alb)
            cpx = e["platform"].get("classicPx")
            if w == 1 and h == 1:
                continue
            if never_below and cpx and (w // 2 < cpx[0] or h // 2 < cpx[1]):
                continue
            pending = _phase(e) == 0
            for t in tex:
                if pending and "plannedPx" not in t:
                    continue  # only the pending target shrinks; existing maps keep their size
                key = "plannedPx" if "plannedPx" in t else "targetPx"
                tw, th = t[key]
                t[key] = [max(1, tw // 2), max(1, th // 2)]
                if key == "plannedPx" and t["plannedPx"][0] * t["plannedPx"][1] <= t["targetPx"][0] * t["targetPx"][1]:
                    t["targetPx"] = [min(t["targetPx"][0], t["plannedPx"][0]), min(t["targetPx"][1], t["plannedPx"][1])]
                    del t["plannedPx"]
            act = {"action": "budget-halve", "from": [w, h], "to": [max(1, w // 2), max(1, h // 2)]}
            if label != "memory-budget":
                act["detail"] = label
            e["platform"]["actions"].append(act)
            new = size(e)
            total += new - sizes[aid]
            sizes[aid] = new
            halvings += 1
            heapq.heappush(heap, (_phase(e), -new, aid))
    if record_bytes:
        for e in entries:
            e["platform"]["estimatedBytes"] = sizes[e["assetId"]]
    current = sum(size(e, planned=False) for e in entries)
    out = {"budgetBytes": budget, "policy": policy, "accountingTarget": target,
           "estimatedBytesBefore": before, "estimatedBytes": total, "budgetHalvings": halvings,
           "estimatedBytesWithoutPendingAi": current,
           "withinBudget": budget is None or total <= budget}
    if fmt_override:
        out["accountingFormat"] = fmt_override
    return out


def enforce_budget(entries: list[dict], profile: dict) -> dict:
    """Apply the memory budgets over all planned assets (in place).

    ``entries`` are plan entries with ``platform.textures`` and
    ``platform.classicPx``. Policy ``report`` only measures; ``reduce-largest``
    halves the currently largest asset (ties: asset ID) until the total fits,
    never below the Classic resolution when ``neverBelowClassic`` is set.
    The returned dict describes ``memoryBudget``; the results of
    ``additionalBudgets`` (applied after it, in profile order, per group) are
    listed under ``additionalBudgets``."""
    mb = profile["memoryBudget"]
    out = _enforce(entries, profile, budget=mb.get("bytes"), policy=mb.get("policy"),
                   target=mb["accountingTarget"], include_mips=mb.get("includeMips", True),
                   fmt_override=None, label="memory-budget", record_bytes=True)
    extra = []
    for b in profile.get("additionalBudgets", []):
        groups: dict[str, list[dict]] = {}
        for e in entries:
            key = _game_of(e["assetId"]) if b.get("scope", "all") == "per-game" else "all"
            groups.setdefault(key, []).append(e)
        for key in sorted(groups):
            r = _enforce(groups[key], profile, budget=b["bytes"], policy=b["policy"],
                         target=b["accountingTarget"], include_mips=b.get("includeMips", True),
                         fmt_override=b.get("accountingFormat"), label=b["budgetId"],
                         record_bytes=False)
            extra.append(dict({"budgetId": b["budgetId"], "scope": b.get("scope", "all"), "group": key}, **r))
    if extra:
        # refresh the main estimate: another budget may have reduced sizes
        for e in entries:
            e["platform"]["estimatedBytes"] = asset_bytes(e["platform"]["textures"], profile)
        out["estimatedBytes"] = sum(e["platform"]["estimatedBytes"] for e in entries)
        out["withinBudget"] = out["budgetBytes"] is None or out["estimatedBytes"] <= out["budgetBytes"]
        out["additionalBudgets"] = extra
    return out


def preprocessing_steps(profile: dict, role: str, alpha_mode: str | None, resized: bool) -> list[str]:
    """Ordered preprocessing step ids for one texture (recorded, not executed)."""
    pp = profile["preprocessing"]
    steps = []
    cs = pp.get("colorSpace", {})
    if role == "albedo":
        steps.append(f"colour-space:{cs.get('color', 'srgb')}")
    else:
        steps.append(f"colour-space:{cs.get('data', 'linear')}")
    al = pp.get("alpha", {})
    if role == "albedo" and alpha_mode in ("cutout", "blend"):
        steps.append(f"alpha:{al.get('mode', 'preserve')}")
        if al.get("dilateEdges"):
            steps.append("alpha:dilate-edges")
        if alpha_mode == "cutout" and al.get("cutoutCoverage"):
            steps.append("alpha:preserve-coverage")
    if resized:
        d = pp["downscale"]
        steps.append(f"downscale:{d['policy']}:{d.get('filter', 'box')}"
                     + (":linear-light" if cs.get("resampleInLinear") and role == "albedo" else ""))
        if role == "normal" and pp.get("normals", {}).get("renormalizeAfterResample", True):
            steps.append("normals:renormalize")
    steps.append(f"mips:{profile['mipPolicy'].get('filter', 'box')}")
    return steps
