"""
Dependency ceilings that a release has proven necessary. No network.

5.50.17: Hypercorn 0.19.0 / 0.19.1 (2026-12-29) left requests hanging (WebDAV replies that never
finish, a stalled request body that is not cut off) while `<1` let a fresh install pick them up.
`setup_pymodules.sh` rewrites requirements.txt, so the ceiling has to be in both.
Before lifting it: install the newer release and run the whole test suite.
"""

from pathlib import Path

from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[2]


def _requirement(name):
    for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
        if line.lower().startswith(name):
            return Requirement(line.split("#")[0].strip())
    raise AssertionError(f"{name} is not in requirements.txt")


def test_hypercorn_stays_below_0_19():
    spec = _requirement("hypercorn").specifier
    assert "0.18.0" in spec
    assert "0.19.0" not in spec and "0.19.1" not in spec


def test_setup_pymodules_writes_the_same_ceiling():
    script = (ROOT / "setup_pymodules.sh").read_text(encoding="utf-8")
    assert '["hypercorn[h3]"]=">=0.18,<0.19"' in script
