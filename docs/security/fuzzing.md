# Parser robustness and fuzz testing (SSTRE-AssetCompiler)

Track SEC (POC-134). Policy: SSTRE `docs/policies/security-maintenance.md`.

## Scope and rules

The AssetCompiler reads untrusted bytes: user-supplied archives and textures, Steam manifests, and JSON configuration. Fuzzing here uses **synthetic seeds generated in code and mutations of them**. No game data, no network, no external targets. Findings are written to a local output directory only.

## Harness

`tests/fuzz_parsers.py` is a deterministic, stdlib-only mutation fuzzer (no extra dependencies, CPU only, one process).

| Target | Entry point | Allowed exceptions |
|---|---|---|
| `tex_header` | `texheader.parse_classic_tex_header` | `TexHeaderError` |
| `tex_decode` | `classic_tex.decode`, then `encode` | `TexCodecError` |
| `archive` | `archives.scan_archive` | `BadZipFile`, `OSError`, `EOFError`, `NotImplementedError` |
| `vdf` | `steam.parse_vdf` | `VdfError` |
| `jcs` | `jcs.canonicalize` on mutated JSON | `CanonicalizationError` |
| `config` | `layers.normalize_config` on mutated JSON | `ConfigError` |

A finding is any other exception, a case slower than `--slow` seconds, a hang (the run aborts with exit code 3 after saving the case), or exceeding the memory cap (`--mem-mb`, Windows job object or POSIX `RLIMIT_AS`). Runs are reproducible from `--seed`.

```
python tests/fuzz_parsers.py --iterations 20000 --seed 1 --out <local dir>
```

Always keep `--mem-mb` set when running unfixed or experimental code. `tests/test_fuzz_smoke.py` runs a short deterministic pass per target in the normal test suite and holds regression tests for fixed findings.

## Results to date

The first harness run found two input-validation weaknesses in the texture codec and the archive inventory (unreleased code). Both are fixed with regression tests in `tests/test_fuzz_smoke.py`; after the fixes, 40 000 cases per target (about 60 s each) ran clean.

## Plan

1. Corpus: keep the seeds in code; add minimized regression cases as tests, never as binary files from real installs.
2. Run a longer pass (for example 10 minutes per target) before every release candidate, and after any change to a parser. Heavy runs go through the shared CPU/GPU lock in quiet mode.
3. Additional targets as they appear: KTX2 reader and texture writers (container header, level index, supercompression and Basis/UASTC data) as soon as the AssetCompiler or Toolkit reads KTX2 input; Toolkit recipe and workflow JSON (`recipe`, `executor`, `jcs`); manifest and pack loaders in `layers`. KTX2 is currently only written or consumed by external tools, so no in-tree parser exists to fuzz.
4. Optional later step: coverage-guided fuzzing (atheris or Hypothesis) on the same targets, in a dedicated optional workflow, not on the normal CI path.
