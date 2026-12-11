"""Verify every sha256 in this delivery tree (standard library only).

Run from the delivery root::

    python verify_delivery.py

Exit code 0 means every file listed in SHA256SUMS is present and unchanged.
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def sha256_file(path: Path) -> str:
    """Return the hex sha256 of ``path``."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def main() -> int:
    """Compare SHA256SUMS against the files on disk; return a process exit code."""
    sums = ROOT / "SHA256SUMS"
    if not sums.is_file():
        print("SHA256SUMS missing", file=sys.stderr)
        return 2
    bad = 0
    checked = 0
    for line in sums.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        digest, _, relative = line.partition("  ")
        if not relative:
            continue
        target = ROOT / relative.strip()
        checked += 1
        if not target.is_file():
            print(f"MISSING {relative}")
            bad += 1
            continue
        if sha256_file(target) != digest.strip().lower():
            print(f"MISMATCH {relative}")
            bad += 1
    print(f"checked={checked} mismatched={bad}")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
