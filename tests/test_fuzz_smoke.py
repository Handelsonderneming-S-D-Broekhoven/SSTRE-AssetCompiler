# SPDX-FileCopyrightText: 2026 Handelsonderneming S.D. Broekhoven, trading as ITEagle Europe
# SPDX-License-Identifier: GPL-3.0-only
"""Fuzz smoke test and regression tests for findings of the parser fuzzer.

All inputs are synthetic. The smoke run is short and deterministic; long
runs use ``python tests/fuzz_parsers.py`` (see docs/security/fuzzing.md).
"""

from __future__ import annotations

import struct
import time
import zipfile

import pytest

pytest.importorskip("numpy")

import fuzz_parsers  # noqa: E402
from sstre_assetcompiler import archives, classic_tex as ct  # noqa: E402

@pytest.mark.parametrize("target", sorted(fuzz_parsers.TARGETS))
def test_fuzz_smoke(target, tmp_path):
    rep = fuzz_parsers.run([target], iterations=300, seed=20261130, out=tmp_path, slow=2.0,
                           hang=30.0, time_limit=20.0, mem_mb=0)
    assert rep["targets"][target]["findings"] == {}


def test_v3_huge_mip_count_is_rejected_quickly():
    """Regression: an int32 mip count used to be expanded into a list before validation."""
    data = (b"TVER" + struct.pack("<i", 3) + b"TDAT"
            + struct.pack("<8i", 1, 8, 4, 1, (1 << 31) - 1, 0, 100, 1) + b"FRMS" + bytes(16))
    t0 = time.monotonic()
    with pytest.raises(ct.TexCodecError):
        ct.decode(data)
    assert time.monotonic() - t0 < 1.0


def test_zip_member_with_empty_name_is_reported_not_crashing(tmp_path):
    """Regression: ZipInfo.is_dir() raises IndexError on an empty member name."""
    p = tmp_path / "t.gro"
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr(zipfile.ZipInfo(""), b"abc")
    with zipfile.ZipFile(p) as zf:
        assert [zi.filename for zi in zf.infolist()] == [""]  # the crafted input is accepted by zipfile
    scan = archives.scan_archive(p)
    assert ("", "empty name") in scan.unsafe
