"""G15 (Phase B Wave 1): dependency-pin floor tripwire.

The S2 fix (18 CVEs → 0) was achieved by pinning six versions in
``requirements.txt`` (cryptography 50.0.0, starlette 1.3.1,
requests 2.33.0, pytest 9.0.3, fastapi 0.133.0, pydantic 2.7.0), but
the only guard against a vulnerable re-pin is the blocking ``pip-audit``
step in CI — no test reads ``requirements.txt`` and a local pytest run
would be green with a vulnerable pin (phase-A audit REPORT.md §3 G15).

This is the cheap tripwire: parse ``requirements.txt`` and assert the
six pins stay at or above their fixed floors. The CI ``pip-audit``
step stays the real guard; this test only stops an accidental
downgrade from passing review unnoticed. Floors are the S2 fixed
versions, not the current pins, so a deliberate upgrade never trips
it — only a downgrade below the known-good version does.
"""

import re
from pathlib import Path

from packaging.version import Version

REQUIREMENTS = Path(__file__).resolve().parent.parent / "requirements.txt"

# package -> lowest version the S2 fix proved CVE-free.
FLOORS = {
    "cryptography": "49.0.0",
    "starlette": "1.3.1",
    "requests": "2.33.0",
    "pytest": "9.0.3",
    "fastapi": "0.133.0",
    "pydantic": "2.7.0",
}

_PIN_RE = re.compile(r"^([A-Za-z0-9_.\-]+)\s*(==|>=|~=|>|<)\s*([^\s#;]+)")


def _parse_requirements():
    pins = {}
    for line in REQUIREMENTS.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = _PIN_RE.match(line)
        assert match, f"unparsable requirements.txt line: {line!r}"
        name, op, version = match.groups()
        pins[name.lower()] = (op, version)
    return pins


def test_security_pins_at_or_above_fixed_floors():
    pins = _parse_requirements()
    for package, floor in FLOORS.items():
        assert package in pins, f"{package} missing from requirements.txt"
        op, pinned = pins[package]
        # The S2 pins are exact (==); a range pin would let a resolver
        # pick a version below the floor, so the tripwire requires ==.
        assert op == "==", f"{package} must be exactly pinned (==), got {op}{pinned}"
        assert Version(pinned) >= Version(floor), (
            f"{package} pinned at {pinned}, below the S2 fixed floor {floor}"
        )


def test_all_requirements_lines_are_exact_pins():
    """Every line in requirements.txt must be an exact ``==`` pin, so
    no dependency can float to an unaudited version on reinstall."""
    pins = _parse_requirements()
    assert pins, "requirements.txt parsed to no pins"
    for package, (op, version) in pins.items():
        assert op == "==", f"{package} must be exactly pinned (==), got {op}{version}"
