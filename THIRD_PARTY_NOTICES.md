# Third-party notices

**Status (2026-11-30):** this repository contains no vendored or redistributed third-party code, data, fonts, images or model weights. No game data is included.

Third-party software is *used* but not distributed. Licences are as declared by the upstream packages (PyPI metadata, checked 2026-11-30):

| Component | Used by | How | License (per upstream) |
|---|---|---|---|
| [NumPy](https://pypi.org/project/numpy/) 2.2.6 | optional extra `image`; tests | installed by the user or CI from PyPI; not vendored | BSD-3-Clause |
| [Pillow](https://pypi.org/project/pillow/) 12.3.0 | optional extra `image`; tests | installed by the user or CI from PyPI; not vendored | MIT-CMU (HPND) |
| [pytest](https://pypi.org/project/pytest/) 8.4.2, [jsonschema](https://pypi.org/project/jsonschema/) 4.26.0 | tests, CI | installed by the developer or CI; not vendored | MIT |
| [REUSE tool](https://pypi.org/project/reuse/) 5.0.2 | CI licence check | installed by CI; not vendored | Apache-2.0 AND CC0-1.0 AND CC-BY-SA-4.0 AND GPL-3.0-or-later |
| [actions/checkout](https://github.com/actions/checkout), [actions/setup-python](https://github.com/actions/setup-python) | `.github/workflows/` | referenced by pinned commit SHA; executed by GitHub; not vendored | MIT |

All of these licences are compatible with this repository's `GPL-3.0-only` licence ([`LICENSE`](LICENSE)). The GNU GPL v3 text in `LICENSE` and `LICENSES/GPL-3.0-only.txt` is the unmodified text published by the Free Software Foundation.

Serious Sam, Croteam and Devolver Digital names and marks belong to their respective owners. This project is unofficial and is not affiliated with or endorsed by them.

Maintenance follows the SSTRE [notices policy](https://github.com/Handelsonderneming-S-D-Broekhoven/SSTRE/blob/main/docs/policies/notices-policy.md): any change that adds a dependency, or vendors, bundles or redistributes third-party material, updates this file in the same pull request.
