# Asset layers, build configuration and platform profiles

Module: `src/sstre_assetcompiler/layers.py` (layers, plan),
`platform_profiles.py` (platform profiles) and `jcs.py` (canonical JSON). CLI:
`sstre-ac plan`, `sstre-ac validate-config`, `sstre-ac profiles`; packaging:
`src/sstre_assetcompiler/package.py`, `ktx2.py`, CLI `sstre-ac package`.
Specification: SSTRE ADR-0009. Schemas (SSTRE umbrella `schemas/`):
`build-config`, `build-manifest`, `platform-profile`, `layer-approvals` and
`asset-pack`. Measurements: SSTRE `docs/experiments/EXP-015-asset-layers-profiles.md`.

## Layers

The build composes seven layers in a **fixed order**. A later layer overrides
an earlier one only for the assets it covers.

| # | Layer id | Default | Supplies an asset when |
|---|---|---|---|
| 1 | `classic-base` | on, cannot be disabled | always; source of truth and fallback |
| 2 | `hd-quality` | on | the source-selection record says `hd` (R08/R10) **and** the selected candidate is verified |
| 3 | `hd-material-maps` | on | maps belong to the final albedo: maps of the selected HD source, or the M01 maps verified for the Classic albedo (`classic_with_hd_maps`). Roles are filtered by the config and by the platform profile |
| 4 | `hd-artwork` | off | the record says `hd_art_candidate` (not UI), the layer is opted in **and** the approvals file approves that exact candidate (optionally pinned by hash) |
| 5 | `hd-interface` | off | as layer 4 for category `ui` (menus, HUD, Netricsa), with its own opt-in. `includeRelayout` also offers higher-resolution, re-laid-out UI images (EXP-012); they still need an approval and are marked `layoutChanged` (2D UI tolerates a mex change, so no firstMip cap) |
| 6 | `ai-enhancement` | quality profile `off` | processes the source chosen by layers 1–5 (see below). It never supplies a source |
| 7 | `overrides` | off | curated or community packs; `replace` supplies a file, `use-classic` forces Classic, `skip-ai` keeps the selected source unprocessed |

The winner for an asset is the contribution from the highest layer; inside a
layer, the higher explicit priority wins, then the lexicographically smaller
stable ID. Override packs are ranked by `priority` (higher first), then
curated before community, then `packId`. Every input list is sorted before use,
so file and list order never change the plan. Layers 4 and 5 never activate
implicitly, and layer 2 never takes a degraded or equivalent copy (those
records say `classic`).

Every plan entry lists the status of all seven layers: `applied`,
`superseded`, `disabled`, `awaiting-approval`, `rejected`, `blocked` (stale or
mismatched approval, unverified candidate), `not-applicable`, `dropped` (maps
incompatible with the final albedo or excluded by the profile), and for
layer 6 `off`, `not-eligible`, `suppressed`, `source-sufficient`,
`platform-capped`, `awaiting-output`.

## Inputs

```sh
sstre-ac validate-config --config build-config.json        # prints hashes to pin
sstre-ac plan --config build-config.json --selection <dir of sel-*.json> \
    [--assets set1/READY.json [--only-listed]] --out plan.json [--summary s.json] [--canonical]
sstre-ac profiles [--show pc-default]
```

- **Build config** (`build-config.schema.json`): layer switches, the quality
  profile, the platform profile (built-in id or inline object), the approvals
  file and the asset packs. Paths are relative to the config. Omitted layers
  take the defaults above. Examples: [`examples/build-config/`](../examples/build-config/).
- **Selection records**: the output of `sstre-ac select-source`. If one asset
  has several records, `selection.policyId`/`policyVersion` in the config
  selects one; otherwise the smallest `record_id` wins and the conflict is
  listed in the manifest.
- **Asset facts** (optional): a texture-set `READY.json` or a JSON list. They
  add firstMip (for the EXP-012 density cap), the decoded PNG hash (so AI
  outputs made from PNGs can be matched) and assets without a record.
- **Approvals** (`layer-approvals.schema.json`): `{assetId, layer, candidateId,
  decision, candidateSha256?, priority?}` entries for layers 4 and 5.

## Layer 6 interface for AI outputs

The AI track delivers outputs as an **asset pack** with `kind:
ai-enhancement` (`asset-pack.schema.json`), listed in the config under
`layers.ai-enhancement.packs`. An entry is used for an asset only if all of
these hold:

1. `assetId` is the plan's asset ID (`classic_tfe:…`), `role` is `albedo`
   (other roles become inferred material maps where HD supplies none);
2. `input.sourceSha256` equals the hash of the source the plan selected:
   `source.sha256` (source file) or `source.imageSha256` (decoded mip-0 PNG,
   from the asset facts or the record). An output made from Classic pixels is
   therefore not used when HD or HD Artwork supplies the source;
3. the pack's `qualityProfile` equals the config's quality profile;
4. `qa.passed` is true;
5. the output keeps the source aspect ratio and is not smaller than the source.

The entry must also carry `sha256` and `px` of the output file and the
`recipeHash` (`resolvedRecipeHash` of the `asset-recipe` document). It should
carry `provenanceSha256` (JCS hash of the `build-provenance` record). Rejected
outputs are listed per asset in `processing.rejectedOutputs`. Without a usable
output, the asset is `awaiting-output` and the plan gives the size to produce
in `processing.plannedPx` (Classic size × profile scale, clamped by the
platform profile, the firstMip cap and the memory budget). A build falls back to
the unprocessed source until the output exists (ADR-0004).

Quality profiles (built in, `data/quality-profiles.json`; a config can add its
own under `qualityProfiles`):

| Profile | Processing |
|---|---|
| `off` | none |
| `conservative` | deterministic SR ×2 for world textures (architecture, terrain, vegetation, props, items, characters, weapons, sky, detail); sources: Classic and HD Quality |
| `standard` | SR ×4 with generative refinement for tileable surfaces and sky; SR ×4 for the rest; SR ×2 for effects; sources: Classic, HD Quality, HD Artwork |

UI, fonts and technical maps are never processed by the built-in profiles.

## Platform profiles

A profile (`platform-profile.schema.json`) is independent of the layers. It
holds size limits, the targets with their container, allowed formats and
default format per role slot (`color-opaque`, `color-alpha`, `normal`,
`mask`), the mip policy, the memory budget and preprocessing settings
(downscale policy and filter, colour space, alpha, normals).

| Profile | Status | Limits | Targets | Budget |
|---|---|---|---|---|
| `pc-default` | provisional | ≤ 4096 per axis, short edge ≤ 2048, ≤ 4 194 304 px (the 2048² upload area of `tex_iNormalSize=11`, EXP-016), firstMip density cap | `raster`: `.tex` v4 RGB8/RGBA8, validated; `rt`: KTX2 BC7/BC5/BC4 (RGBA8 allowed), render-tested (EXP-009) | 2 GiB raster, report only; Vulkan texture pool 512 MiB per game, reduce largest first |
| `pc-low-memory` | provisional | ≤ 2048 per axis, ≤ 1 048 576 px (`tex_iNormalSize=10`) | as above, BC1 for opaque colour on RT; only normal maps | 512 MiB raster and the Vulkan pool, reduce largest first |
| `legacy-constrained` | **hypothetical** | ≤ 512, power of two | 16-bit, palettised, ASTC, ETC2: all **not validated** placeholders | 32 MiB, may go below Classic |

The hypothetical profile has invented round numbers and contains no platform-SDK
information. Applying a profile:

1. firstMip density cap (when firstMip is known and mex is kept): a replacement
   may not exceed 2^firstMip × the Classic size (EXP-012);
2. power-of-two rounding if required (per axis, downward);
3. downscale until all limits hold (`halve-until-fit`, or `fit-exact`);
4. memory budget over all assets: `reduce-largest` halves the largest asset
   (ties: asset ID) until the total fits, never below the Classic size when
   `neverBelowClassic` is set. Planned AI sizes count and are reduced first; an
   AI gain that the budget removes entirely becomes `platform-capped`;
5. further budgets (`additionalBudgets`, in profile order), e.g. the Vulkan
   texture pool, with the same policy; `scope: per-game` budgets are applied
   per asset-ID prefix (`classic_tfe`, `classic_tse`), since one runtime loads
   one game. Their results are listed in `summary.budget.additionalBudgets`
   and their halvings carry the budget ID as `detail`;
6. formats per target and role, and the ordered preprocessing steps.

### Engine settings

`engineSettings` lists console variables the runtime needs for the profile.
Both PC profiles set `sam_iVideoSetup=3` (custom setup, so the shipped
`GLSettings` scripts do not overwrite the values), `tex_iNormalSize`
(11 on `pc-default`, 10 on `pc-low-memory`) and `tex_iNormalQuality=22`
(32-bit OpenGL uploads), as recommended by EXP-016. The packager writes them
to `Scripts/SSTRE/TextureProfile.ini` (CRLF, deterministic); activate it with
`SeriousSam.exe +script Scripts\SSTRE\TextureProfile.ini` (EXP-016 used the
same `+script` mechanism), or with `include "Scripts\SSTRE\TextureProfile.ini";` from
another startup script: EXP-019 observed that only the last `+script` argument
of a command line is executed. The shipped `GLSettings` scripts are never written,
and a profile cannot name one. `tex_iNormalSize` = N limits every upload to
4^N pixels, so `textureLimits.maxPixels` must not exceed 4^N (checked).
Note that these console variables are persistent in the runtime: after one
run with the script they stay set until changed.

The fixed Classic-VK Vulkan texture pool (EXP-016: 536 870 912 bytes, every
format stored as RGBA8, not growable) is recorded as the `vulkan-texture-pool`
budget with `accountingFormat: rgba8`. It counts all planned assets of a game,
which is an upper bound for one level.

Every change is an action in `platform.actions`. Material maps share the
candidate's size (`pxAssumed`) until the HD plugin records map sizes.

## Effective build manifest

`plan` writes `build-manifest.schema.json`: the frozen `effectiveConfig` (layer
switches, quality profile definition, the full platform profile, approvals,
packs by version and hash, the selection record set by hash, the asset facts
hash), the per-asset plan and a summary. Hashes are SHA-256 over RFC 8785
canonical JSON, written `sha256:<hex>`:

- `effectiveConfigHash` = H(effectiveConfig); `planHash` = H({effectiveConfig, assets});
- pins for approvals and packs are JCS hashes of the parsed document with its
  list put in canonical order (approvals by asset, layer, candidate; pack
  entries by asset and role), so formatting and list order do not matter;
  `validate-config` prints them;
- a selection record is hashed without `generated_at`.

The manifest contains no timestamps, so two runs on the same inputs write
byte-identical files. The default output is indented, key-sorted UTF-8 with LF
line ends; `--canonical` writes the exact RFC 8785 bytes. Manifests reference
proprietary assets: keep them local (GATE-05).

## Limitations

- Records do not carry firstMip; the density cap applies only to assets with
  facts (EXP-012 headroom: about 83 % of textures allow ≥ 4×).
- The planner plans; `sstre-ac package` (below) executes the plan.
- Map sizes are assumed equal to the candidate size.
- The firstMip cap also limits the RT target, because one target size is
  planned per texture.

## Per-level asset scope

```sh
sstre-ac level-scope <Classic install> --edition classic_tfe --level Levels/01_Hatshepsut.wld     [--level ...] -o scope.json
sstre-ac plan --config build-config.json --selection <records> [--assets facts.json]     --scope scope.json [--scope ...] --out plan.json
```

`level-scope` reads every complete `DICT` chunk of the world files (black-box
observation: `DICT`, int32 count, `DFNM` + int32 length + name per entry,
`DEND`) and keeps the `.tex` names that exist in the install's archives. Each
entry carries header facts (size, firstMip, alpha mode, frames, file hash) and a
path-based fallback category (`levelscope.CATEGORY_RULES`), which the planner
uses only for assets without a selection record. Textures that entity classes
load from code, or that models name internally, are not in the world dictionary
and so not in the scope [ASM].

`plan --scope` plans exactly the union of the given scopes (several levels of
one game are deduplicated by asset ID); the scope files also count as asset
facts after any `--assets` files (earlier files win per field). The scope is
recorded in `effectiveConfig.assetScope`. With a scope, per-game budgets such as
the Vulkan pool count only the scoped assets.

## Packaging a runtime overlay

```sh
sstre-ac package --plan plan.json --classic-root classic_tfe=<Classic TFE install> \
    [--hd-images <HD image dir>] [--pack-dir <asset-pack dir>] [--bc-encoder <compressonatorcli>] \
    [--targets raster,rt] [--no-32bit] [--force] --out <overlay dir>
```

The packager re-checks `planHash`, reads every packaged asset's Classic `.tex`
from the given install and checks it against the plan, and checks AI and
override outputs and HD sources against the hashes the plan recorded. It
writes, relative to the game root:

| Output | When | Content |
|---|---|---|
| `<virtual path>.tex` | albedo is not the Classic original (HD, AI, override) | v4 replacement with the Classic mex, frames 1 only; `TEX_32BIT` set (unless `--no-32bit`); size = the planned size fitted to Classic × 2^k, k ≤ firstMip |
| `OverridenTextures/Compressed/<path>.ktx2` | as above, or when material maps are applied | RT albedo (EXP-002/EXP-009 layout; RT prefers it over the loose `.tex`) |
| `…_n.ktx2` | an HD normal map is applied | X/Y/Z in R/G/B; the two-channel HD layout (X in alpha, Y in green) is detected and expanded |
| `…_rme.ktx2` | an HD gloss map is applied | R = 255 − gloss (green channel), G = metallic 0, B = emission 0 [ASM: conversion choice] |
| `Scripts/SSTRE/TextureProfile.ini` | the profile has `engineSettings` | see above |
| `SSTRE/package-manifest.json` | always | provenance: plan and profile hashes, options and encoders, per asset the inputs (with hashes) and every output with its steps, the file list with SHA-256, `packageHash` |

KTX2 files use the profile's RT format per role. With `--bc-encoder` (an
external `compressonatorcli`, `-fd <BCn> -miplevels 20`, as in EXP-002) BC1/BC3/
BC4/BC5/BC7 are produced and the result is checked (vkFormat and size);
without it the built-in clean-room writer (`ktx2.py`, from the Khronos KTX 2.0
specification) writes RGBA8 with a box-filtered mip chain, recorded as a
`format-fallback` step. AO and height maps have no RT slot and are listed as
skipped. Multi-frame and effect textures are not packaged.

The package is deterministic (no timestamps or absolute paths; the same
inputs give byte-identical files and `packageHash`). It references proprietary
assets: keep it local (GATE-05).
