# SPDX-FileCopyrightText: 2026 Handelsonderneming S.D. Broekhoven, trading as ITEagle Europe
# SPDX-License-Identifier: GPL-3.0-only
"""Deterministic, stdlib-only mutation fuzzer for the untrusted-input parsers.

Inputs are synthetic: seed files are generated here and then mutated. No game
data, no network, no files outside ``--out``. Contract per target: the parser
may raise only its documented error types; any other exception, a case slower
than ``--slow`` seconds, a hang, or exceeding the memory limit is a finding.
Findings are written to ``--out`` as ``<target>-<kind>-<id>.bin``.

Usage (from the repository root)::

    python tests/fuzz_parsers.py --iterations 20000 --seed 1 --out <dir>
    python tests/fuzz_parsers.py --targets tex_header,tex_decode --time-limit 120

A hang ends the process with exit code 3 after the offending case has been
saved. Exit code 1 means findings, 0 means clean. CPU-only, a single process,
peak memory capped (``--mem-mb``).
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import random
import struct
import sys
import tempfile
import threading
import time
import traceback
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

INTERESTING_I32 = [0, 1, -1, 2, 3, 7, 8, 16, 255, 256, 4096, 65535, 65536, 1 << 20,
                   1 << 24, 1 << 30, (1 << 31) - 1, -(1 << 31), -2]


# --- seeds -------------------------------------------------------------------

def _anim(entries):
    b = b"ANIMADAT" + struct.pack("<i", len(entries))
    for name, spf, idx in entries:
        b += name.ljust(32, b"\0") + struct.pack("<fi", spf, len(idx)) + struct.pack(f"<{len(idx)}i", *idx)
    return b


def tex_seeds() -> list[bytes]:
    rnd = random.Random(7)

    def px(n):
        return bytes(rnd.randrange(256) for _ in range(n))

    seeds = []
    for flags, bpp in ((0, 3), (1, 4)):
        seeds.append(b"TVER" + struct.pack("<i", 4) + b"TDAT" + struct.pack("<6i", flags, 8, 4, 3, 0, 1)
                     + b"FRMS" + px(8 * 4 * bpp) + _anim([(b"A", 0.1, [0])]))
        seeds.append(b"TVER" + struct.pack("<i", 4) + b"TDAT" + struct.pack("<6i", flags, 16, 16, 5, 1, 2)
                     + b"FRMS" + px(2 * 8 * 8 * bpp) + _anim([(b"A", 0.1, [0, 1]), (b"B", 0.2, [])])
                     + b"BAST" + b"DFNM" + struct.pack("<i", 4) + b"base")
    sizes = [(8, 4), (4, 2), (2, 1)]
    fs = 2 * sum(a * b for a, b in sizes)
    seeds.append(b"TVER" + struct.pack("<i", 3) + b"TDAT" + struct.pack("<8i", 1, 8, 4, 1, 3, 0, fs, 1)
                 + b"FRMS" + px(fs) + _anim([(b"A", 0.1, [0])]))
    seeds.append(b"TVER" + struct.pack("<i", 4) + b"TDAT" + struct.pack("<6i", 0, 8, 8, 4, 0, 1)
                 + b"FXDT" + px(40) + _anim([(b"A", 0.1, [0])]))
    return seeds


def zip_seeds() -> list[bytes]:
    out = []
    for method in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", method) as zf:
            zf.writestr("dir1/a.bin", b"TVER" + bytes(60))
            zf.writestr("dir2/b.bin", bytes(range(200)) * 3)
            zf.writestr("../evil.txt", b"x")
            zf.writestr("dir/", b"")
        out.append(buf.getvalue())
    return out


def vdf_seeds() -> list[bytes]:
    return [b'"AppState"\n{\n\t"appid"\t"1"\n\t"name" "x" // c\n\t"UserConfig"\n\t{\n\t\t"language" "english"\n\t}\n}\n',
            b'"a" { "b" { "c" "d\\"e" } }']


def json_seeds() -> list[bytes]:
    docs = [
        {"configFormatVersion": "1.0.0",
         "layers": {"classic-base": {"enabled": True},
                    "hd-material-maps": {"enabled": False, "roles": ["normal"]}},
         "platformProfile": "pc-default"},
        {"a": [1, 2.5, -0.0, 1e21, "xé😀", None, True], "b": {"z": 1, "a": {"k": []}}},
    ]
    return [json.dumps(d).encode() for d in docs]


# --- targets -----------------------------------------------------------------

def _t_tex_header(b: bytes) -> None:
    from sstre_assetcompiler import texheader as th
    th.sniff_format(b[:64])
    h = th.parse_classic_tex_header(b)
    th.texture_info(h)


def _t_tex_decode(b: bytes) -> None:
    from sstre_assetcompiler import classic_tex as ct
    t = ct.decode(b)
    t.alpha_mode()
    ct.encode(t)  # whatever decode accepts must also encode


def _t_archive(b: bytes) -> None:
    from sstre_assetcompiler import archives as ar
    with tempfile.TemporaryDirectory(prefix="sstre-fuzz-") as d:
        p = Path(d) / "x.gro"
        p.write_bytes(b)
        ar.scan_archive(p)


def _t_vdf(b: bytes) -> None:
    from sstre_assetcompiler import steam
    steam.parse_vdf(b.decode("utf-8", "replace"))


def _json_or_none(b: bytes):
    try:
        return json.loads(b.decode("utf-8"))
    except (ValueError, RecursionError):
        return None


def _t_jcs(b: bytes) -> None:
    from sstre_assetcompiler import jcs
    v = _json_or_none(b)
    if v is not None:
        jcs.canonicalize(v)


def _t_config(b: bytes) -> None:
    from sstre_assetcompiler import layers
    v = _json_or_none(b)
    if isinstance(v, dict):
        layers.normalize_config(v)


def _allowed():
    from sstre_assetcompiler import classic_tex as ct, texheader as th, steam, jcs, layers
    return {
        "tex_header": (th.TexHeaderError,),
        "tex_decode": (ct.TexCodecError,),
        "archive": (zipfile.BadZipFile, OSError, EOFError, NotImplementedError),
        "vdf": (steam.VdfError,),
        "jcs": (jcs.CanonicalizationError,),
        "config": (layers.ConfigError,),
    }


TARGETS = {
    "tex_header": (_t_tex_header, tex_seeds),
    "tex_decode": (_t_tex_decode, tex_seeds),
    "archive": (_t_archive, zip_seeds),
    "vdf": (_t_vdf, vdf_seeds),
    "jcs": (_t_jcs, json_seeds),
    "config": (_t_config, json_seeds),
}


# --- mutation ----------------------------------------------------------------

def mutate(rnd: random.Random, data: bytes, pool: list[bytes]) -> bytes:
    b = bytearray(data)
    for _ in range(rnd.choice((1, 1, 2, 3, 6))):
        op = rnd.randrange(8)
        if not b:
            b = bytearray(rnd.choice(pool))
        i = rnd.randrange(len(b))
        if op == 0:
            b[i] ^= 1 << rnd.randrange(8)
        elif op == 1:
            b[i] = rnd.choice((0, 0xFF, 0x7F, 0x80, rnd.randrange(256)))
        elif op in (2, 3) and len(b) >= 4:  # overwrite a 32-bit field
            i = min(i & ~3, len(b) - 4)
            struct.pack_into("<i", b, i, rnd.choice(INTERESTING_I32))
        elif op == 4:
            del b[i:i + rnd.randrange(1, 16)]
        elif op == 5:
            b[i:i] = bytes(rnd.randrange(256) for _ in range(rnd.randrange(1, 16)))
        elif op == 6:  # truncate
            del b[i:]
        else:  # splice from another seed
            o = rnd.choice(pool)
            j = rnd.randrange(len(o)) if o else 0
            b[i:i + rnd.randrange(0, 32)] = o[j:j + rnd.randrange(0, 48)]
        if len(b) > 1 << 16:
            del b[1 << 16:]
    return bytes(b)


# --- resource guards ---------------------------------------------------------

def limit_memory(mb: int) -> str:
    """Best-effort cap on this process's memory (Windows job object / POSIX rlimit)."""
    if mb <= 0:
        return "none"
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes as w
            k = ctypes.WinDLL("kernel32", use_last_error=True)
            k.CreateJobObjectW.restype = w.HANDLE
            k.GetCurrentProcess.restype = w.HANDLE
            k.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
            k.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
            job = k.CreateJobObjectW(None, None)

            class Basic(ctypes.Structure):
                _fields_ = [("a", ctypes.c_int64), ("b", ctypes.c_int64), ("LimitFlags", w.DWORD),
                            ("c", ctypes.c_size_t), ("d", ctypes.c_size_t), ("e", w.DWORD),
                            ("f", ctypes.c_size_t), ("g", w.DWORD), ("h", w.DWORD)]

            class Io(ctypes.Structure):
                _fields_ = [(n, ctypes.c_uint64) for n in "abcdef"]

            class Ext(ctypes.Structure):
                _fields_ = [("Basic", Basic), ("Io", Io), ("ProcessMemoryLimit", ctypes.c_size_t),
                            ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcess", ctypes.c_size_t),
                            ("PeakJob", ctypes.c_size_t)]

            e = Ext()
            e.Basic.LimitFlags = 0x100  # JOB_OBJECT_LIMIT_PROCESS_MEMORY
            e.ProcessMemoryLimit = mb << 20
            ok = k.SetInformationJobObject(job, 9, ctypes.byref(e), ctypes.sizeof(e))
            ok = ok and k.AssignProcessToJobObject(job, k.GetCurrentProcess())
            return "job-object" if ok else "unavailable"
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (mb << 20, mb << 20))
        return "rlimit-as"
    except Exception as exc:  # noqa: BLE001 - the guard is best effort
        return f"unavailable ({exc})"


def save(out: Path, target: str, kind: str, case: bytes) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    p = out / f"{target}-{kind}-{hashlib.sha256(case).hexdigest()[:12]}.bin"
    p.write_bytes(case)
    return p


class Watchdog:
    """Saves the running case and exits with code 3 if it runs longer than ``limit`` seconds."""

    def __init__(self, limit: float, out: Path):
        self.limit, self.out = limit, out
        self.start = None
        self.case = b""
        self.name = ""
        threading.Thread(target=self._run, daemon=True).start()

    def arm(self, name: str, case: bytes) -> None:
        self.name, self.case, self.start = name, case, time.monotonic()

    def disarm(self) -> None:
        self.start = None

    def _run(self) -> None:
        while True:
            time.sleep(0.2)
            s = self.start
            if s is not None and time.monotonic() - s > self.limit:
                p = save(self.out, self.name, "hang", self.case)
                sys.stderr.write(f"HANG in {self.name}: case saved to {p}\n")
                sys.stderr.flush()
                os._exit(3)


# --- driver ------------------------------------------------------------------

def run(targets, iterations, seed, out, slow, hang, time_limit, mem_mb) -> dict:
    guard = limit_memory(mem_mb)
    allowed = _allowed()
    wd = Watchdog(hang, out)
    report = {"seed": seed, "memory_guard": guard, "targets": {}}
    for name in targets:
        fn, seeds_fn = TARGETS[name]
        pool = seeds_fn()
        rnd = random.Random(f"{seed}:{name}")
        deadline = time.monotonic() + time_limit if time_limit else None
        findings: dict[str, dict] = {}
        n = 0
        for n in range(iterations):
            if deadline and time.monotonic() > deadline:
                break
            case = pool[n] if n < len(pool) else mutate(rnd, rnd.choice(pool), pool)
            wd.arm(name, case)
            t0 = time.monotonic()
            try:
                fn(case)
            except allowed[name]:
                pass
            except MemoryError:
                wd.disarm()
                f = findings.setdefault("MemoryError", {"kind": "memory", "count": 0,
                                                        "file": str(save(out, name, "mem", case))})
                f["count"] += 1
            except Exception as exc:  # noqa: BLE001 - this is the point of the fuzzer
                wd.disarm()
                tb = traceback.extract_tb(exc.__traceback__)[-1]
                key = f"{type(exc).__name__}@{Path(tb.filename).name}:{tb.lineno}"
                f = findings.setdefault(key, {"kind": "exception", "msg": str(exc)[:120], "count": 0,
                                              "file": str(save(out, name, "exc", case))})
                f["count"] += 1
            finally:
                wd.disarm()
            dt = time.monotonic() - t0
            if dt > slow:
                f = findings.setdefault("slow", {"kind": "slow", "count": 0, "max_s": 0.0,
                                                 "file": str(save(out, name, "slow", case))})
                f["count"] += 1
                f["max_s"] = round(max(f["max_s"], dt), 3)
        report["targets"][name] = {"cases": n + 1, "findings": findings}
    return report


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--targets", default=",".join(TARGETS))
    ap.add_argument("--iterations", type=int, default=5000, help="cases per target")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--out", type=Path, default=Path("fuzz-out"))
    ap.add_argument("--slow", type=float, default=0.5, help="seconds before a case counts as slow")
    ap.add_argument("--hang", type=float, default=10.0, help="seconds before the run is aborted")
    ap.add_argument("--time-limit", type=float, default=None, help="total seconds per target")
    ap.add_argument("--mem-mb", type=int, default=2048, help="process memory cap in MB (0 = off)")
    a = ap.parse_args(argv)
    rep = run(a.targets.split(","), a.iterations, a.seed, a.out, a.slow, a.hang, a.time_limit, a.mem_mb)
    print(json.dumps(rep, indent=2))
    return 1 if any(t["findings"] for t in rep["targets"].values()) else 0


if __name__ == "__main__":
    sys.exit(main())
