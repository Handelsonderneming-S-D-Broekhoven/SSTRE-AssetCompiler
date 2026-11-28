# SPDX-FileCopyrightText: 2026 Handelsonderneming S.D. Broekhoven, trading as ITEagle Europe
# SPDX-License-Identifier: GPL-3.0-only
"""Command line: ``sstre-ac fingerprint | detect | inventory | tex-* | select-source | plan | package``.

All commands are read-only on the installs. Output goes to stdout or to the
file given with ``-o``; keep outputs in a local workspace, never in a repo.
"""

from __future__ import annotations

import argparse
import json
import sys
import zipfile
from pathlib import Path

from . import __version__
from .editions import (DEFAULT_INCLUDES, PROFILE_EDITIONS, SOURCE_EDITIONS, FingerprintError,
                       HashCache, build_report, detect_install, generate_profile,
                       load_fingerprints)
from .inventory import build_inventory


def _write_json(doc, out: Path | None) -> None:
    text = json.dumps(doc, indent=1, ensure_ascii=False) + "\n"
    if out is None:
        sys.stdout.write(text)
    else:
        out.write_text(text, encoding="utf-8")


def _pair(s: str) -> tuple[str, str]:
    if "=" not in s:
        raise argparse.ArgumentTypeError("expected GLOB=EDITION")
    glob, ed = s.rsplit("=", 1)
    if ed not in SOURCE_EDITIONS:
        raise argparse.ArgumentTypeError(f"unknown edition '{ed}'")
    return glob, ed


def _root_pair(s: str) -> tuple[str, Path]:
    if "=" not in s:
        raise argparse.ArgumentTypeError("expected EDITION=ROOT")
    ed, root = s.split("=", 1)
    return ed, Path(root)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="sstre-ac", description=__doc__.splitlines()[0])
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    fp = sub.add_parser("fingerprint", help="write a local fingerprint profile for an install")
    fp.add_argument("root", type=Path)
    fp.add_argument("--edition", required=True, choices=PROFILE_EDITIONS)
    fp.add_argument("--profile-id", required=True)
    fp.add_argument("--include", action="append", metavar="GLOB",
                    help=f"files to fingerprint, relative to root (default: {' '.join(DEFAULT_INCLUDES)})")
    fp.add_argument("--exclude", action="append", default=[], metavar="GLOB")
    fp.add_argument("--file-edition", action="append", default=[], type=_pair,
                    metavar="GLOB=EDITION", help="per-file source edition (e.g. for Fusion packs)")
    fp.add_argument("--include-mods", action="store_true")
    fp.add_argument("-o", "--output", type=Path)

    for name, hlp in (("detect", "detect editions of installs (game-edition-report)"),
                      ("inventory", "inventory archives of installs (asset-inventory)")):
        p = sub.add_parser(name, help=hlp)
        p.add_argument("roots", type=Path, nargs="+")
        p.add_argument("--fingerprints", type=Path, action="append", default=[],
                       help="local fingerprint file (repeatable)")
        p.add_argument("--include-mods", action="store_true",
                       help="do not exclude third-party Mods/ content")
        p.add_argument("-o", "--output", type=Path)
        if name == "detect":
            p.add_argument("--hash-unlisted", action="store_true",
                           help="also hash archives not listed in the matched profile")
        else:
            p.add_argument("--all-archives", action="store_true",
                           help="also inventory archives not listed in the matched profile")
            p.add_argument("--edition", choices=SOURCE_EDITIONS,
                           help="override the source edition of every archive")
            p.add_argument("--jobs", type=int, default=4)
            p.add_argument("--summary", type=Path, help="write aggregate counts here")
            p.add_argument("--report", type=Path, help="also write the detection report here")

    ti = sub.add_parser("tex-info", help="print metadata of a Classic .tex file")
    ti.add_argument("file", type=Path)
    td = sub.add_parser("tex-decode", help="decode a Classic .tex to PNG(s) + JSON sidecar")
    td.add_argument("file", type=Path)
    td.add_argument("-o", "--out-dir", type=Path, required=True)
    te = sub.add_parser("tex-encode", help="build a v4 .tex from PNG frame(s) + sidecar JSON")
    te.add_argument("meta", type=Path, help="sidecar JSON written by tex-decode")
    te.add_argument("frames", type=Path, nargs="+")
    te.add_argument("-o", "--output", type=Path, required=True)
    te.add_argument("--32bit", dest="force_32bit", action="store_true",
                    help="also set TEX_32BIT (flag bit 1); default keeps the sidecar flags")
    tr = sub.add_parser("tex-replace",
                        help="write a higher-resolution replacement with identical logical size")
    tr.add_argument("original", type=Path)
    tr.add_argument("frames", type=Path, nargs="+")
    tr.add_argument("-o", "--output", type=Path, required=True)
    tr.add_argument("--no-32bit", dest="force_32bit", action="store_false",
                    help="keep the original flags exactly (default: set TEX_32BIT, flag bit 1)")
    tx = sub.add_parser("tex-extract", help="extract a user-selected texture set (local only)")
    tx.add_argument("root", type=Path)
    tx.add_argument("--selection", type=Path, required=True)
    tx.add_argument("-o", "--out-dir", type=Path, required=True)
    rt = sub.add_parser("tex-roundtrip", help="round-trip every .tex in installs; counts only")
    rt.add_argument("roots", type=Path, nargs="+")
    ss = sub.add_parser("select-source", help="per-asset Classic/HD/HD-art source selection")
    ss.add_argument("--requests", type=Path, required=True,
                    help="JSON list of selection requests (see docs/source-selection.md)")
    ss.add_argument("--policy", type=Path, help="policy/threshold JSON (default: built in)")
    ss.add_argument("-o", "--out-dir", type=Path, required=True)
    pl = sub.add_parser("plan", help="resolve the layered per-asset build plan (ADR-0009)")
    pl.add_argument("--config", type=Path, required=True, help="build-config JSON")
    pl.add_argument("--selection", type=Path, action="append", required=True,
                    help="directory of sel-*.json records or a JSON file (repeatable)")
    pl.add_argument("--assets", type=Path, action="append",
                    help="asset facts: texture-set READY.json, asset scope or a JSON list (repeatable; "
                         "earlier files win)")
    pl.add_argument("--scope", type=Path, action="append",
                    help="plan exactly the assets of these scopes (level-scope output; repeatable, union)")
    pl.add_argument("--only-listed", action="store_true",
                    help="plan only the assets listed in --assets")
    pl.add_argument("--out", type=Path, required=True, help="build manifest to write")
    pl.add_argument("--summary", type=Path, help="also write the summary block here")
    pl.add_argument("--canonical", action="store_true",
                    help="write RFC 8785 canonical bytes instead of the indented form")
    vc = sub.add_parser("validate-config", help="check a build-config, its approvals and packs")
    vc.add_argument("--config", type=Path, required=True)
    vc.add_argument("--verify-files", action="store_true",
                    help="also re-hash every file listed in the asset packs")
    ls = sub.add_parser("level-scope", help="asset scope (textures) of levels, from the world dictionary")
    ls.add_argument("root", type=Path, help="Classic install (read-only)")
    ls.add_argument("--edition", required=True, choices=SOURCE_EDITIONS)
    ls.add_argument("--level", action="append", required=True, help="level virtual path (repeatable)")
    ls.add_argument("-o", "--output", type=Path, required=True)
    pk = sub.add_parser("package", help="assemble a runtime overlay from a resolved plan (local only)")
    pk.add_argument("--plan", type=Path, required=True, help="build manifest written by 'plan'")
    pk.add_argument("--classic-root", action="append", required=True, type=_root_pair,
                    metavar="EDITION=ROOT", help="Classic install for an edition (repeatable)")
    pk.add_argument("--hd-images", type=Path, action="append", default=[],
                    help="directory of HD source images + JSON sidecars (repeatable)")
    pk.add_argument("--pack-dir", type=Path, action="append", default=[],
                    help="asset-pack directory with pack.json (repeatable)")
    pk.add_argument("--bc-encoder", type=Path,
                    help="compressonatorcli executable for BCn KTX2 (default: RGBA8 KTX2, built in)")
    pk.add_argument("--targets", default="raster,rt", help="comma-separated: raster, rt")
    pk.add_argument("--no-32bit", dest="force_32bit", action="store_false",
                    help="do not set TEX_32BIT on raster replacements")
    pk.add_argument("--force", action="store_true", help="replace a previous package in --out")
    pk.add_argument("--out", type=Path, required=True, help="overlay directory to write")
    pf = sub.add_parser("profiles", help="list built-in platform and quality profiles")
    pf.add_argument("--show", metavar="ID", help="print one platform profile")
    return ap


def _layer_cmd(args) -> int:
    from . import layers
    from . import platform_profiles as plat
    from .jcs import canonicalize, dumps_pretty
    if args.cmd == "profiles":
        if args.show:
            sys.stdout.write(dumps_pretty(plat.load_builtin(args.show)))
            return 0
        for pid in plat.BUILTIN_PROFILES:
            p = plat.load_builtin(pid)
            print(f"platform {pid:20s} {p['status']:12s} {p['title']}")
        for qid, q in sorted(layers.builtin_quality_profiles().items()):
            print(f"quality  {qid:20s} {q.get('description', '')}")
        return 0
    if args.cmd == "validate-config":
        cfg, warnings = layers.validate_config(args.config, verify_files=args.verify_files)
        for w in warnings:
            print(f"warning: {w}", file=sys.stderr)
        for k, v in sorted(cfg["pins"].items()):
            print(f"{k} {v}")
        en = [n for n in layers.LAYERS if n != "ai-enhancement" and cfg["layers"][n]["enabled"]]
        print(f"{args.config}: OK; layers on: {', '.join(en)}; quality profile "
              f"{cfg['qualityProfileId']}; platform profile {cfg['platformProfile']['profileId']}",
              file=sys.stderr)
        return 0
    manifest = layers.build_plan(args.config, args.selection, args.assets, args.only_listed, args.scope)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    if args.canonical:
        args.out.write_bytes(canonicalize(manifest) + b"\n")
    else:
        args.out.write_bytes(dumps_pretty(manifest).encode("utf-8"))
    if args.summary:
        args.summary.write_bytes(dumps_pretty(
            {"planHash": manifest["planHash"], "effectiveConfigHash": manifest["effectiveConfigHash"],
             "summary": manifest["summary"]}).encode("utf-8"))
    s = manifest["summary"]
    print(f"plan: {s['assets']} assets; supplied by {s['suppliedBy']}; AI {s['aiEnhancement']};"
          f" planHash {manifest['planHash']}", file=sys.stderr)
    return 0


def _tex_cmd(args) -> int:
    from . import classic_tex as ct
    if args.cmd == "tex-info":
        from .texio import metadata
        _write_json(metadata(ct.decode(args.file.read_bytes())), None)
        return 0
    if args.cmd == "tex-decode":
        from . import texio
        tex = ct.decode(args.file.read_bytes())
        args.out_dir.mkdir(parents=True, exist_ok=True)
        stem = args.file.stem
        doc = {"texture": texio.metadata(tex), **texio.export(tex, args.out_dir, stem)}
        _write_json(doc, args.out_dir / f"{stem}.json")
        return 0
    if args.cmd in ("tex-encode", "tex-replace"):
        from . import texio
        frames = [texio.load_png(p) for p in args.frames]
        if args.cmd == "tex-encode":
            meta = json.loads(args.meta.read_text(encoding="utf-8"))
            tex = texio.texture_from_export(meta.get("texture", meta), frames)
            if args.force_32bit:
                tex.flags |= ct.FLAG_32BIT
        else:
            tex = ct.make_replacement(ct.decode(args.original.read_bytes()), frames,
                                      force_32bit=args.force_32bit)
        args.output.write_bytes(ct.encode(tex))
        print(f"{args.output}: {tex.width}x{tex.height} px, mex {tex.mex_width}x"
              f"{tex.mex_height}, firstMip {tex.first_mip}, fineMips {tex.fine_mips}, "
              f"flags 0x{tex.flags:x}",
              file=sys.stderr)
        return 0
    if args.cmd == "tex-extract":
        from .texextract import extract_set
        sel = json.loads(args.selection.read_text(encoding="utf-8"))
        ready = extract_set(args.root, sel, args.out_dir)
        print(f"extracted {ready['count']}, missing {len(ready['missing'])}", file=sys.stderr)
        return 0
    if args.cmd == "tex-roundtrip":
        from .texextract import roundtrip_counts
        _write_json(roundtrip_counts(args.roots), None)
        return 0
    raise AssertionError(args.cmd)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.cmd.startswith("tex-"):
            return _tex_cmd(args)
        if args.cmd in ("plan", "validate-config", "profiles"):
            return _layer_cmd(args)
        if args.cmd == "level-scope":
            from .jcs import dumps_pretty
            from .levelscope import level_scope
            doc = level_scope(args.root, args.edition, args.level)
            args.output.write_bytes(dumps_pretty(doc).encode("utf-8"))
            print(f"level-scope: {len(doc['levels'])} level(s), {len(doc['assets'])} textures, "
                  f"{len(doc['missing'])} missing; scopeHash {doc['scopeHash']}", file=sys.stderr)
            return 0
        if args.cmd == "package":
            from .package import package
            doc = package(args.plan, args.out, classic_roots=dict(args.classic_root),
                          hd_dirs=args.hd_images, pack_dirs=args.pack_dir, bc_encoder=args.bc_encoder,
                          force_32bit=args.force_32bit,
                          targets=tuple(t for t in args.targets.split(",") if t), force=args.force)
            s = doc["summary"]
            print(f"package: {s['assets']} assets, {s['files']} files, {s['bytes']} bytes; outputs "
                  f"{s['outputs']}; skipped {s['skipped']}; packageHash {doc['packageHash']}",
                  file=sys.stderr)
            return 0
        if args.cmd == "select-source":
            from .source_select import run_cli
            return run_cli(args.requests, args.policy, args.out_dir)
        if args.cmd == "fingerprint":
            doc = generate_profile(args.root, args.edition, args.profile_id,
                                   includes=args.include or DEFAULT_INCLUDES,
                                   excludes=args.exclude, file_editions=args.file_edition,
                                   include_mods=args.include_mods)
            _write_json(doc, args.output)
            return 0
        profiles, meta = load_fingerprints(args.fingerprints)
        cache = HashCache()
        entries, matched = [], []
        for root in args.roots:
            entry, profile = detect_install(root, profiles, cache=cache,
                                            hash_unlisted=getattr(args, "hash_unlisted", False),
                                            include_mods=args.include_mods)
            entries.append(entry)
            matched.append((root.resolve(), profile, entry.get("steam")))
            print(f"{root}: {entry['status']} {entry['detected_edition']}"
                  f" ({entry.get('profile_id', '-')})", file=sys.stderr)
        report = build_report(entries, meta)
        if args.cmd == "detect":
            _write_json(report, args.output)
            return 0
        if args.report:
            _write_json(report, args.report)
        doc, summary = build_inventory(matched, jobs=args.jobs, all_archives=args.all_archives,
                                       edition_override=args.edition,
                                       include_mods=args.include_mods, cache=cache)
        _write_json(doc, args.output)
        if args.summary:
            _write_json(summary, args.summary)
        print(f"inventory: {len(doc['sources'])} sources, {len(doc['assets'])} assets,"
              f" {summary['elapsed_s']} s", file=sys.stderr)
        return 0
    except (FingerprintError, OSError, zipfile.BadZipFile, ValueError) as exc:
        print(f"sstre-ac: error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
